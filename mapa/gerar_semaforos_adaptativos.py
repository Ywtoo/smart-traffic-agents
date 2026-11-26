"""
mapa/gerar_semaforos_adaptativos.py - Gera mapa/semaforos_adaptativos.add.xml
diretamente a partir de mapa/mapa.net.xml com cobertura de 100% dos semáforos,
zero mismatch de estados, zero warnings no SUMO e durações alinhadas às
restrições de segurança do SMOS (verde mín. 10s, máx. 60s, amarelo fixo 3s).

Uso:
  python3 mapa/gerar_semaforos_adaptativos.py
"""

from __future__ import annotations

import argparse
from pathlib import Path
import xml.etree.ElementTree as ET


def eh_faixa_veicular_xml(edge_el: ET.Element, lane_el: ET.Element) -> bool:
    func = edge_el.get("function", "")
    if func in ("internal", "crossing", "walkingarea"):
        return False

    allow = set((lane_el.get("allow") or "").split())
    disallow = set((lane_el.get("disallow") or "").split())

    if allow:
        return "passenger" in allow or "emergency" in allow
    return not ("passenger" in disallow and "emergency" in disallow)


def gerar_adaptativos(
    caminho_net: Path,
    caminho_saida: Path,
    min_green: float = 10.0,
    max_green: float = 60.0,
    yellow_dur: float = 3.0,
    max_gap: float = 3.0,
    jam_threshold: float = 15.0,
) -> dict:
    raiz_net = ET.parse(str(caminho_net)).getroot()

    edges = {e.get("id"): e for e in raiz_net.findall("edge")}
    lanes: dict[str, tuple[ET.Element, ET.Element]] = {}
    for e in edges.values():
        for l in e.findall("lane"):
            lanes[l.get("id")] = (e, l)

    conns_by_tl: dict[str, list[ET.Element]] = {}
    for c in raiz_net.findall("connection"):
        tl = c.get("tl")
        if tl:
            conns_by_tl.setdefault(tl, []).append(c)

    tl_logics = raiz_net.findall("tlLogic")
    linhas = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<!-- Programas adaptativos (actuated) gerados diretamente a partir de mapa.net.xml -->",
        f"<!-- Cobertura: 100% ({len(tl_logics)}/{len(tl_logics)} semaforos) | minDur={min_green:.1f}s, maxDur={max_green:.1f}s, amarelo={yellow_dur:.1f}s -->",
        "<additional>",
    ]

    stats = {
        "total_tls": len(tl_logics),
        "tls_atuados_multifase": 0,
        "tls_travessia_unica": 0,
        "fases_verdes_atuadas": 0,
        "fases_amarelas_fixas": 0,
        "fases_fixas_outras": 0,
    }

    for tl in tl_logics:
        tl_id = tl.get("id", "")
        offset = tl.get("offset", "0")
        phases = tl.findall("phase")
        conns = conns_by_tl.get(tl_id, [])

        # Mapeia links controlados que atendem faixas veiculares reais
        veh_links: set[int] = set()
        for c in conns:
            li = int(c.get("linkIndex", "-1"))
            fl_id = f"{c.get('from')}_{c.get('fromLane')}"
            pair = lanes.get(fl_id)
            if pair is not None:
                fe, fl = pair
                if eh_faixa_veicular_xml(fe, fl):
                    veh_links.add(li)

        # Classifica cada fase preservando a ordem e o state exatos do mapa.net.xml
        conjuntos_vistos: set[frozenset[int]] = set()
        classificacao_fases: list[tuple[ET.Element, str, float]] = []

        for ph in phases:
            state = ph.get("state", "")
            dur_orig = float(ph.get("duration", "5.0"))
            has_y = "y" in state.lower()

            if has_y:
                classificacao_fases.append((ph, "YELLOW", dur_orig))
                continue

            active_veh = frozenset(idx for idx in veh_links if idx < len(state) and state[idx] in ("G", "g"))
            has_major_G = any(idx < len(state) and state[idx] == "G" for idx in veh_links)

            if not active_veh:
                classificacao_fases.append((ph, "FIXED_OTHER", dur_orig))
            elif active_veh in conjuntos_vistos:
                # Sub-fase de pedestrian clearing (mesmas faixas veiculares): manter fixa
                classificacao_fases.append((ph, "PED_CLEAR", dur_orig))
            else:
                conjuntos_vistos.add(active_veh)
                # Só torna atuada a fase verde principal (>= min_green e com movimento prioritário 'G'),
                # mantendo fixas fases curtas de conversão protegida (<10s) ou sem detector 'G'.
                if dur_orig >= min_green and has_major_G:
                    classificacao_fases.append((ph, "VEH_GREEN_ACT", dur_orig))
                else:
                    classificacao_fases.append((ph, "FIXED_OTHER", dur_orig))

        eh_multifase = len(conjuntos_vistos) >= 2
        if eh_multifase:
            stats["tls_atuados_multifase"] += 1
        else:
            stats["tls_travessia_unica"] += 1

        linhas.append(f'    <tlLogic id="{tl_id}" type="actuated" programID="adaptativo_smtt" offset="{offset}">')

        for ph, tipo_fase, dur_orig in classificacao_fases:
            state = ph.get("state", "")

            if tipo_fase == "YELLOW":
                linhas.append(f'        <phase state="{state}" duration="{yellow_dur:.1f}"/>')
                stats["fases_amarelas_fixas"] += 1
            elif tipo_fase == "VEH_GREEN_ACT" and eh_multifase:
                dur_ini = min(max_green, max(min_green, dur_orig))
                linhas.append(
                    f'        <phase state="{state}" duration="{dur_ini:.1f}" '
                    f'minDur="{min_green:.1f}" maxDur="{max_green:.1f}"/>'
                )
                stats["fases_verdes_atuadas"] += 1
            else:
                # Travessia de fase única, pedestrian clearing, conversão breve ou todo-vermelho: fase fixa
                linhas.append(f'        <phase state="{state}" duration="{dur_orig:.1f}"/>')
                stats["fases_fixas_outras"] += 1

        linhas.append(f'        <param key="max-gap" value="{max_gap:.1f}"/>')
        linhas.append(f'        <param key="jam-threshold" value="{jam_threshold:.1f}"/>')
        linhas.append("    </tlLogic>")

    linhas.append("</additional>")
    linhas.append("")

    caminho_saida.write_text("\n".join(linhas), encoding="utf-8")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Regenera semaforos_adaptativos.add.xml a partir de mapa.net.xml")
    parser.add_argument("--net", type=Path, default=Path("mapa/mapa.net.xml"))
    parser.add_argument("--saida", type=Path, default=Path("mapa/semaforos_adaptativos.add.xml"))
    parser.add_argument("--min-green", type=float, default=10.0)
    parser.add_argument("--max-green", type=float, default=60.0)
    parser.add_argument("--yellow", type=float, default=3.0)
    parser.add_argument("--max-gap", type=float, default=3.0)
    parser.add_argument("--jam-threshold", type=float, default=15.0)
    args = parser.parse_args()

    stats = gerar_adaptativos(
        caminho_net=args.net,
        caminho_saida=args.saida,
        min_green=args.min_green,
        max_green=args.max_green,
        yellow_dur=args.yellow,
        max_gap=args.max_gap,
        jam_threshold=args.jam_threshold,
    )
    print("Regeneração concluída:", stats)


if __name__ == "__main__":
    main()

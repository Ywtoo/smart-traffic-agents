"""
mapa/normalizar_velocidades.py - Normaliza velocidades incoerentes herdadas do
OpenStreetMap em mapa/mapa.net.xml de acordo com a hierarquia viária urbana de Aracaju,
preservando integralmente IDs, geometrias, conexões, comentários e <tlLogic>.

Regras de teto (nunca eleva vias que já possuem limite inferior realista):
  - Av. Presidente Tancredo Neves e arteriais/primárias (highway.primary/trunk e links): 16.67 m/s (60 km/h)
  - Vias secundárias/coletoras (highway.secondary/tertiary e links): 13.89 m/s (50 km/h)
  - Vias locais/residenciais/transversais menores: 11.11 m/s (40 km/h)
  - Faixas internas de interseção (function="internal"): teto de 16.67 m/s (60 km/h)

Uso:
  python3 mapa/normalizar_velocidades.py
"""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import re
import xml.etree.ElementTree as ET

RE_ATTR = re.compile(r'(\w+)="([^"]*)"')
RE_SPEED = re.compile(r'speed="([0-9.]+)"')

TETO_ARTERIAL = 16.67  # 60 km/h
TETO_COLETORA = 13.89  # 50 km/h
TETO_LOCAL = 11.11     # 40 km/h

TIPOS_ARTERIAIS = {
    "highway.motorway",
    "highway.motorway_link",
    "highway.trunk",
    "highway.trunk_link",
    "highway.primary",
    "highway.primary_link",
}

TIPOS_COLETORAS = {
    "highway.secondary",
    "highway.secondary_link",
    "highway.tertiary",
    "highway.tertiary_link",
}


def _eh_faixa_veicular(attrs_edge: dict[str, str], attrs_lane: dict[str, str]) -> bool:
    func = attrs_edge.get("function", "")
    if func in ("crossing", "walkingarea"):
        return False
    allow = set(attrs_lane.get("allow", "").split())
    disallow = set(attrs_lane.get("disallow", "").split())
    if allow:
        return "passenger" in allow or "emergency" in allow
    return not ("passenger" in disallow and "emergency" in disallow)


def _determinar_teto_e_categoria(attrs_edge: dict[str, str]) -> tuple[float, str]:
    func = attrs_edge.get("function", "")
    if func == "internal":
        return TETO_ARTERIAL, "internal"

    nome = attrs_edge.get("name", "").lower()
    etype = attrs_edge.get("type", "")

    if "tancredo" in nome or etype in TIPOS_ARTERIAIS:
        return TETO_ARTERIAL, "arterial_primaria"
    if etype in TIPOS_COLETORAS:
        return TETO_COLETORA, "secundaria_coletora"
    return TETO_LOCAL, "local_residencial"


def normalizar_velocidades(caminho_net: Path) -> dict:
    linhas_orig = caminho_net.read_text(encoding="utf-8").splitlines(keepends=True)
    linhas_novas: list[str] = []

    attrs_edge_atual: dict[str, str] = {}
    edge_alterada_atual = False
    edges_alteradas_por_cat: Counter[str] = Counter()
    lanes_alteradas_por_cat: Counter[str] = Counter()
    lanes_alteradas_por_tipo: Counter[str] = Counter()

    for linha in linhas_orig:
        s = linha.strip()

        if s.startswith("<edge "):
            attrs_edge_atual = dict(RE_ATTR.findall(s))
            edge_alterada_atual = False
            linhas_novas.append(linha)
            continue

        if s.startswith("</edge>"):
            attrs_edge_atual = {}
            edge_alterada_atual = False
            linhas_novas.append(linha)
            continue

        if s.startswith("<lane ") and attrs_edge_atual:
            attrs_lane = dict(RE_ATTR.findall(s))
            if _eh_faixa_veicular(attrs_edge_atual, attrs_lane) and "speed" in attrs_lane:
                spd_atual = float(attrs_lane["speed"])
                teto, cat = _determinar_teto_e_categoria(attrs_edge_atual)
                if spd_atual > teto + 1e-6:
                    nova_linha = RE_SPEED.sub(f'speed="{teto:.2f}"', linha, count=1)
                    linhas_novas.append(nova_linha)
                    lanes_alteradas_por_cat[cat] += 1
                    etype = attrs_edge_atual.get("type", "") or attrs_edge_atual.get("function", "<sem_type>")
                    lanes_alteradas_por_tipo[etype] += 1
                    if not edge_alterada_atual:
                        edges_alteradas_por_cat[cat] += 1
                        edge_alterada_atual = True
                    continue

        linhas_novas.append(linha)

    conteudo_final = "".join(linhas_novas)
    # Valida integridade XML antes de sobrescrever o arquivo
    ET.fromstring(conteudo_final)
    caminho_net.write_text(conteudo_final, encoding="utf-8")

    return {
        "total_edges_alteradas": sum(edges_alteradas_por_cat.values()),
        "total_lanes_alteradas": sum(lanes_alteradas_por_cat.values()),
        "edges_por_categoria": dict(edges_alteradas_por_cat),
        "lanes_por_categoria": dict(lanes_alteradas_por_cat),
        "lanes_por_tipo_osm": dict(lanes_alteradas_por_tipo),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Normaliza velocidades veiculares em mapa.net.xml")
    parser.add_argument("--net", type=Path, default=Path("mapa/mapa.net.xml"))
    args = parser.parse_args()

    stats = normalizar_velocidades(args.net)
    print("Normalização de velocidades concluída:")
    for k, v in stats.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()

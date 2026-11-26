"""
cenarios/cenarios.py - Gerador desacoplado de cenários SUMO (tráfego comum + emergências).

Uso completo (gera tráfego comum, emergências e .sumocfg):
  python3 -m cenarios.cenarios --rede mapa/mapa.net.xml --taz mapa/bairros.taz.xml --bairros mapa/bairros.add.xml --saida cenarios

Uso apenas para regerar rotas de emergência preservando rotas_*_comum.rou.xml:
  python3 -m cenarios.cenarios --rede mapa/mapa.net.xml --taz mapa/bairros.taz.xml --saida cenarios --apenas-emergencias
"""

from __future__ import annotations

import argparse
from collections import deque
import os
from pathlib import Path
import random
import subprocess
import sys
import xml.etree.ElementTree as ET

CENARIOS = {
    "pequeno": {"periodo_chegada": "3.0", "qtd_emergencias": 10},
    "medio": {"periodo_chegada": "1.2", "qtd_emergencias": 15},
    "maximo": {"periodo_chegada": "0.55", "qtd_emergencias": 20},
}


def localizar_random_trips() -> str:
    sumo_home = os.environ.get("SUMO_HOME", "/usr/share/sumo")
    caminho = os.path.join(sumo_home, "tools", "randomTrips.py")
    if not os.path.exists(caminho):
        raise FileNotFoundError(
            f"randomTrips.py não encontrado em {caminho}. Defina export SUMO_HOME=/usr/share/sumo"
        )
    return caminho


def limpar_mapa_versao_antiga(caminho_mapa: Path) -> None:
    """
    Remove classes de veículos muito recentes do mapa.net.xml que fazem
    versões mais antigas do SUMO (Linux) travarem durante a leitura.
    """
    texto = caminho_mapa.read_text(encoding="utf-8")
    classes_futuristas = ["container", "cable_car", "subway", "aircraft", "wheelchair", "scooter", "drone"]

    mudou = False
    for cls in classes_futuristas:
        if cls in texto:
            texto = texto.replace(f" {cls}", "").replace(f"{cls} ", "")
            mudou = True

    if mudou:
        caminho_mapa.write_text(texto, encoding="utf-8")
        print(f"[Aviso] O mapa '{caminho_mapa.name}' foi higienizado para compatibilidade com sua versão do SUMO.")


def _carregar_grafo_emergencia(caminho_rede: Path) -> tuple[dict[str, dict], dict[str, list[str]], dict[str, str]]:
    """
    Extrai o grafo direcionado de arestas trafegáveis por veículos da classe 'emergency',
    identificando quais arestas pertencem à Av. Tancredo Neves e quais chegam a semáforos.
    """
    raiz = ET.parse(str(caminho_rede)).getroot()
    edges: dict[str, dict] = {}
    lanes_emerg: set[str] = set()
    for e in raiz.findall("edge"):
        if e.get("function") in ("internal", "crossing", "walkingarea"):
            continue
        eid = e.get("id", "")
        permite_emerg = False
        comprimento = 0.0
        for l in e.findall("lane"):
            allow = set((l.get("allow") or "").split())
            disallow = set((l.get("disallow") or "").split())
            if (allow and "emergency" in allow) or (not allow and "emergency" not in disallow):
                permite_emerg = True
                lanes_emerg.add(l.get("id", ""))
                comprimento = max(comprimento, float(l.get("length", "0.0")))
        if permite_emerg and eid:
            edges[eid] = {
                "name": (e.get("name") or "").strip(),
                "type": (e.get("type") or "").strip(),
                "length": comprimento,
            }

    adj: dict[str, list[str]] = {}
    tl_por_edge: dict[str, str] = {}
    for c in raiz.findall("connection"):
        fr = c.get("from", "")
        to = c.get("to", "")
        fr_lane = f"{fr}_{c.get('fromLane', '')}"
        to_lane = f"{to}_{c.get('toLane', '')}"
        c_allow = set((c.get("allow") or "").split())
        c_disallow = set((c.get("disallow") or "").split())
        conn_permite_emerg = (not c_allow or "emergency" in c_allow) and ("emergency" not in c_disallow)
        # Garante que a conexão e ambas as faixas específicas são trafegáveis por 'emergency'
        if conn_permite_emerg and fr_lane in lanes_emerg and to_lane in lanes_emerg:
            viz = adj.setdefault(fr, [])
            if to not in viz:
                viz.append(to)
            tl = c.get("tl")
            if tl:
                tl_por_edge[fr] = tl

    return edges, adj, tl_por_edge


def _bfs_caminho(adj: dict[str, list[str]], origem: str, destino: str) -> list[str]:
    if origem == destino:
        return [origem]
    pai: dict[str, str | None] = {origem: None}
    fila = deque([origem])
    while fila:
        u = fila.popleft()
        for v in adj.get(u, ()):
            if v not in pai:
                pai[v] = u
                if v == destino:
                    caminho = []
                    cur: str | None = destino
                    while cur is not None:
                        caminho.append(cur)
                        cur = pai[cur]
                    caminho.reverse()
                    return caminho
                fila.append(v)
    return []


def _contar_tls_distintos(caminho: list[str], tl_por_edge: dict[str, str]) -> int:
    tls: list[str] = []
    for eid in caminho:
        tl = tl_por_edge.get(eid)
        if tl and (not tls or tls[-1] != tl):
            tls.append(tl)
    return len(tls)


def _construir_pool_rotas_emergencia(caminho_rede: Path) -> tuple[list[list[str]], list[list[str]], list[list[str]]]:
    """
    Constrói pools de rotas 100% conectadas e com múltiplos semáforos consecutivos:
      - corredor_sentido_a: trechos longos ao longo da Av. Tancredo Neves (sentido A)
      - corredor_sentido_b: trechos longos ao longo da Av. Tancredo Neves (sentido B)
      - rotas_transversais: acessos/corredores secundários cruzando interseções semaforizadas
    """
    edges, adj, tl_por_edge = _carregar_grafo_emergencia(caminho_rede)
    tanc_primary = [
        eid for eid, info in edges.items()
        if "tancredo" in info["name"].lower() and info["type"] == "highway.primary"
    ]
    tanc_set = set(tanc_primary)

    in_deg = {u: 0 for u in tanc_primary}
    out_deg = {u: 0 for u in tanc_primary}
    for u in tanc_primary:
        for v in adj.get(u, ()):
            if v in tanc_set:
                out_deg[u] += 1
                in_deg[v] += 1

    starts = [u for u in tanc_primary if in_deg[u] == 0]
    ends = [u for u in tanc_primary if out_deg[u] == 0]

    # Encontra os dois eixos completos (ida e volta) da Av. Presidente Tancredo Neves
    eixos_completos: list[list[str]] = []
    for s in starts:
        melhor_path: list[str] = []
        melhor_score = -1.0
        for t in ends:
            path = _bfs_caminho(adj, s, t)
            if not path:
                continue
            n_tls = _contar_tls_distintos(path, tl_por_edge)
            tanc_ratio = sum(1 for u in path if u in tanc_set) / len(path)
            score = n_tls * 1000.0 + sum(edges[u]["length"] for u in path) * tanc_ratio
            if n_tls >= 6 and tanc_ratio >= 0.80 and score > melhor_score:
                melhor_score = score
                melhor_path = path
        if melhor_path:
            eixos_completos.append(melhor_path)

    if len(eixos_completos) < 2:
        raise RuntimeError(
            f"Não foi possível localizar os dois sentidos da Av. Tancredo Neves (encontrados: {len(eixos_completos)})."
        )

    def _derivar_variacoes_corredor(eixo: list[str]) -> list[list[str]]:
        """Deriva o corredor completo e sub-trechos longos (>= 5 semáforos e >= 2200 m)."""
        variacoes = [eixo]
        n = len(eixo)
        recortes = [
            (0, int(n * 0.85)),
            (int(n * 0.12), n),
            (int(n * 0.08), int(n * 0.90)),
            (int(n * 0.18), n),
        ]
        for ini, fim in recortes:
            sub = eixo[ini:fim]
            if len(sub) >= 15:
                comp = sum(edges[u]["length"] for u in sub)
                n_tls = _contar_tls_distintos(sub, tl_por_edge)
                if comp >= 2200.0 and n_tls >= 5 and sub not in variacoes:
                    variacoes.append(sub)
        return variacoes

    pool_a = _derivar_variacoes_corredor(eixos_completos[0])
    pool_b = _derivar_variacoes_corredor(eixos_completos[1])

    # Constrói rotas transversais/combinadas (avenidas secundárias/primárias fora da Tancredo)
    candidatos_sec = [
        eid for eid, info in edges.items()
        if eid not in tanc_set
        and info["type"] in ("highway.primary", "highway.secondary", "highway.tertiary")
        and info["length"] >= 40.0
    ]
    rng = random.Random(2026)
    rng.shuffle(candidatos_sec)

    pool_transv: list[list[str]] = []
    # Combina origens secundárias com destinos secundários ou sobre a Tancredo passando por >= 3 semáforos
    destinos_sec = candidatos_sec[40:100] + [eixos_completos[0][-1], eixos_completos[1][-1]]
    for src in candidatos_sec[:40]:
        if len(pool_transv) >= 8:
            break
        for dst in destinos_sec:
            if src == dst:
                continue
            path = _bfs_caminho(adj, src, dst)
            if not path:
                continue
            comp = sum(edges[u]["length"] for u in path)
            n_tls = _contar_tls_distintos(path, tl_por_edge)
            tanc_ratio = sum(1 for u in path if u in tanc_set) / len(path)
            if 1800.0 <= comp <= 4800.0 and n_tls >= 3 and tanc_ratio < 0.50:
                pool_transv.append(path)
                break

    if not pool_transv:
        pool_transv = [pool_a[0], pool_b[0]]

    return pool_a, pool_b, pool_transv


def gerar_rotas_emergencia_estruturadas(
    caminho_rede: Path,
    caminho_saida: Path,
    qtd_total: int,
    duracao: int,
    seed: int = 99,
    pool_cache: tuple[list[list[str]], list[list[str]], list[list[str]]] | None = None,
) -> dict:
    """
    Gera arquivo .rou.xml de emergências balanceado entre ambulâncias e viaturas policiais
    (ambas vClass="emergency"), com 80% no eixo bidirecional da Av. Tancredo Neves e 20%
    em corredores transversais/secundários, espaçados uniformemente ao longo da simulação.
    """
    if pool_cache is None:
        pool_a, pool_b, pool_transv = _construir_pool_rotas_emergencia(caminho_rede)
    else:
        pool_a, pool_b, pool_transv = pool_cache

    rng = random.Random(seed)
    inicio_janela = 120.0
    # Margem de 600s antes do fim para permitir conclusão da travessia dentro do horizonte
    fim_janela = max(inicio_janela + 300.0, float(duracao - 600))
    passo = (fim_janela - inicio_janela) / max(1, qtd_total - 1) if qtd_total > 1 else 0.0

    qtd_corredor = round(qtd_total * 0.80)
    qtd_sentido_a = qtd_corredor // 2
    qtd_sentido_b = qtd_corredor - qtd_sentido_a
    qtd_transv = qtd_total - qtd_corredor

    # Intercala de forma equilibrada: Sentido A, Sentido B, Sentido A, Sentido B, Transversal...
    sequencia_buckets: list[str] = []
    ia, ib, it = 0, 0, 0
    while len(sequencia_buckets) < qtd_total:
        if ia < qtd_sentido_a:
            sequencia_buckets.append("A")
            ia += 1
        if ib < qtd_sentido_b and len(sequencia_buckets) < qtd_total:
            sequencia_buckets.append("B")
            ib += 1
        if ia < qtd_sentido_a and len(sequencia_buckets) < qtd_total:
            sequencia_buckets.append("A")
            ia += 1
        if ib < qtd_sentido_b and len(sequencia_buckets) < qtd_total:
            sequencia_buckets.append("B")
            ib += 1
        if it < qtd_transv and len(sequencia_buckets) < qtd_total:
            sequencia_buckets.append("T")
            it += 1

    veiculos: list[tuple[float, str, str, list[str], str]] = []
    idx_amb = 0
    idx_pol = 0
    for i, bucket in enumerate(sequencia_buckets):
        depart_base = inicio_janela + i * passo
        jitter = rng.uniform(-12.0, 12.0) if i > 0 and i < qtd_total - 1 else 0.0
        depart = max(60.0, round(depart_base + jitter, 2))

        if i % 2 == 0:
            v_type = "ambulancia"
            v_id = f"ambulancia_{idx_amb}"
            idx_amb += 1
        else:
            v_type = "policia"
            v_id = f"policia_{idx_pol}"
            idx_pol += 1

        if bucket == "A":
            rota = pool_a[i % len(pool_a)]
        elif bucket == "B":
            rota = pool_b[i % len(pool_b)]
        else:
            rota = pool_transv[i % len(pool_transv)]

        veiculos.append((depart, v_id, v_type, rota, bucket))

    veiculos.sort(key=lambda item: item[0])

    linhas = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<!-- Rotas estruturadas de veículos de emergência (ambulâncias e viaturas policiais) -->",
        f"<!-- Total={qtd_total} | Corredor Av. Tancredo Neves (ida/volta)={qtd_corredor} (80%) | Transversais={qtd_transv} (20%) -->",
        '<routes xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="http://sumo.dlr.de/xsd/routes_file.xsd">',
        '    <vType id="ambulancia" vClass="emergency" guiShape="emergency" color="1,1,1" maxSpeed="22.22" speedFactor="1.15"/>',
        '    <vType id="policia" vClass="emergency" guiShape="police" color="0,0.4,1" maxSpeed="25.00" speedFactor="1.20"/>',
    ]

    for depart, v_id, v_type, rota, _bucket in veiculos:
        edges_str = " ".join(rota)
        linhas.append(f'    <vehicle id="{v_id}" type="{v_type}" depart="{depart:.2f}" departLane="best" departSpeed="max">')
        linhas.append(f'        <route edges="{edges_str}"/>')
        linhas.append("    </vehicle>")

    linhas.append("</routes>")
    linhas.append("")
    caminho_saida.write_text("\n".join(linhas), encoding="utf-8")

    return {
        "arquivo": caminho_saida.name,
        "total": qtd_total,
        "ambulancias": idx_amb,
        "policia": idx_pol,
        "corredor_tancredo": qtd_corredor,
        "sentido_a": qtd_sentido_a,
        "sentido_b": qtd_sentido_b,
        "transversais": qtd_transv,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Gera cenários de tráfego para o SUMO.")
    parser.add_argument("--rede", type=Path, required=True, help="Caminho para o arquivo .net.xml")
    parser.add_argument("--taz", type=Path, required=True, help="Caminho para o arquivo .taz.xml")
    parser.add_argument("--bairros", type=Path, default=None, help="Caminho opcional para polígonos .add.xml")
    parser.add_argument("--saida", type=Path, required=True, help="Pasta onde os cenários serão salvos")
    parser.add_argument("--duracao", type=int, default=3600, help="Duração da simulação em segundos")
    parser.add_argument(
        "--apenas-emergencias",
        action="store_true",
        help="Regera apenas rotas_*_emerg.rou.xml preservando rotas_*_comum.rou.xml e os .sumocfg",
    )
    args = parser.parse_args()

    args.saida.mkdir(parents=True, exist_ok=True)

    # 1. Higieniza o mapa antes de qualquer coisa para evitar o erro do randomTrips
    limpar_mapa_versao_antiga(args.rede)

    pool_emergencia = _construir_pool_rotas_emergencia(args.rede)

    if args.apenas_emergencias:
        for idx, (nome, params) in enumerate(CENARIOS.items()):
            arq_rotas_emerg = args.saida / f"rotas_{nome}_emerg.rou.xml"
            res = gerar_rotas_emergencia_estruturadas(
                caminho_rede=args.rede,
                caminho_saida=arq_rotas_emerg,
                qtd_total=params["qtd_emergencias"],
                duracao=args.duracao,
                seed=99 + idx * 17,
                pool_cache=pool_emergencia,
            )
            print(f"[Emergências] {res}")
        print(f"\nConcluído! Rotas de emergência atualizadas em: {args.saida.resolve()}")
        return

    random_trips = localizar_random_trips()
    rel_rede = os.path.relpath(args.rede.resolve(), args.saida.resolve())
    rel_taz = os.path.relpath(args.taz.resolve(), args.saida.resolve())
    adicionais = [rel_taz]
    if args.bairros and args.bairros.exists():
        adicionais.insert(0, os.path.relpath(args.bairros.resolve(), args.saida.resolve()))

    for idx, (nome, params) in enumerate(CENARIOS.items()):
        arq_rotas_comuns = args.saida / f"rotas_{nome}_comum.rou.xml"
        arq_rotas_emerg = args.saida / f"rotas_{nome}_emerg.rou.xml"
        arq_sumocfg = args.saida / f"cenario_{nome}.sumocfg"
        trips_temp = args.saida / "trips_temp.xml"

        print(f"\n[1/2] Gerando tráfego para cenário '{nome}'...")
        subprocess.run(
            [
                sys.executable,
                random_trips,
                "-n", str(args.rede),
                "-a", str(args.taz),
                "-o", str(trips_temp),
                "-r", str(arq_rotas_comuns),
                "-b", "0",
                "-e", str(args.duracao),
                "-p", params["periodo_chegada"],
                "--vclass", "passenger",
                "--min-distance", "800",
                "--fringe-factor", "5",
                "--random-depart",
                "--seed", "42",
                "--validate",
            ],
            check=True,
        )

        res_em = gerar_rotas_emergencia_estruturadas(
            caminho_rede=args.rede,
            caminho_saida=arq_rotas_emerg,
            qtd_total=params["qtd_emergencias"],
            duracao=args.duracao,
            seed=99 + idx * 17,
            pool_cache=pool_emergencia,
        )
        print(f"    -> Emergências: {res_em}")

        if trips_temp.exists():
            trips_temp.unlink()

        print(f"[2/2] Criando '{arq_sumocfg.name}'...")
        conteudo_cfg = f"""<?xml version="1.0" encoding="UTF-8"?>
<configuration>
    <input>
        <net-file value="{rel_rede}"/>
        <route-files value="{arq_rotas_comuns.name},{arq_rotas_emerg.name}"/>
        <additional-files value="{','.join(adicionais)}"/>
    </input>
    <time>
        <begin value="0"/>
        <end value="{args.duracao}"/>
    </time>
    <processing>
        <time-to-teleport value="300"/>
    </processing>
</configuration>
"""
        arq_sumocfg.write_text(conteudo_cfg, encoding="utf-8")

    print(f"\nConcluído! Cenários salvos em: {args.saida.resolve()}")


if __name__ == "__main__":
    main()

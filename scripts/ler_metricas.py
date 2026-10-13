"""
================================================================================
LEITOR DE MÉTRICAS — compara rodadas de simulação (antes x depois)
================================================================================
Cada rodada do SUMO escreve um tripinfo.xml (pasta simulacoes/outputs/...).
Este script lê esses arquivos e imprime uma tabelinha comparativa. Sem
dependências externas — só a biblioteca padrão do Python.

Métricas calculadas (uma linha por viagem no tripinfo):
  - Espera total      : soma de arrival_waitTime  -> é o que f(n)=g(n)+h(n) minimiza
  - Espera média      : por viagem
  - Tempo médio       : duração média da viagem (door-to-door)
  - Throughput        : nº de viagens que chegaram ao destino

USO:
  python scripts/ler_metricas.py simulacoes/outputs/pico/rodada_01.xml
  python scripts/ler_metricas.py A.xml B.xml            # compara as duas
  python scripts/ler_metricas.py A.xml B.xml --rotulo fixo --rotulo2 agentes
================================================================================
"""

import argparse
import glob
import os
import xml.etree.ElementTree as ET


def metricas_de_um_tripinfo(caminho: str) -> dict:
    """Percorre o tripinfo e acumula as 4 métricas."""
    n = espera_total = tempo_total = 0.0
    for _, trip in ET.iterparse(caminho, events=("end",)):
        if trip.tag not in ("trip", "tripinfo"):
            continue
        n += 1
        espera_total += float(trip.get("waitingTime",
                                trip.get("arrival_waitTime", 0.0)))
        tempo_total += float(trip.get("duration", 0.0))
        trip.clear()  # não guarda a árvore inteira na memória
    return {
        "viagens": int(n),
        "espera_total_s": espera_total,
        "espera_media_s": espera_total / n if n else 0.0,
        "tempo_medio_s": tempo_total / n if n else 0.0,
    }


def carregar(caminho_ou_pasta: str) -> dict:
    """Aceita um .xml, uma pasta (junta todos os rodada_*.xml) ou um glob."""
    if os.path.isdir(caminho_ou_pasta):
        caminhos = sorted(glob.glob(os.path.join(caminho_ou_pasta, "**", "*.xml"),
                                    recursive=True))
        caminhos = [c for c in caminhos if "tripinfo" in os.path.basename(c)
                     or "rodada" in os.path.basename(c)]
    else:
        caminhos = sorted(glob.glob(caminho_ou_pasta))
    if not caminhos:
        raise SystemExit(f"nenhum tripinfo encontrado em: {caminho_ou_pasta}")
    acumulado = {"viagens": 0, "espera_total_s": 0.0,
                 "espera_media_s": 0.0, "tempo_medio_s": 0.0}
    n_peso = 0.0
    for c in caminhos:
        m = metricas_de_um_tripinfo(c)
        acumulado["viagens"] += m["viagens"]
        acumulado["espera_total_s"] += m["espera_total_s"]
        n_peso += m["viagens"]
        acumulado["_tw"] = acumulado.get("_tw", 0.0) + m["espera_media_s"] * m["viagens"]
        acumulado["_tt"] = acumulado.get("_tt", 0.0) + m["tempo_medio_s"] * m["viagens"]
    if n_peso:
        acumulado["espera_media_s"] = acumulado.pop("_tw") / n_peso
        acumulado["tempo_medio_s"] = acumulado.pop("_tt") / n_peso
    return acumulado


def tabela(rodadas: list[tuple[str, dict]]) -> str:
    chaves = [("viagens", "Viagens", "{:.0f}"),
              ("espera_total_s", "Espera total (s-veh)", "{:,.0f}"),
              ("espera_media_s", "Espera média (s/viaj)", "{:.2f}"),
              ("tempo_medio_s", "Tempo médio (s/viaj)", "{:.2f}")]
    linhas = ["| Métrica | " + " | ".join(nome for nome, _ in rodadas) + " | Δ % |",
              "|---|" + "---|" * (len(rodadas) + 1)]
    for chave, rotulo, fmt in chaves:
        vals = [m[chave] for _, m in rodadas]
        delta = ""
        if len(vals) == 2 and vals[0]:
            pct = (vals[1] - vals[0]) / vals[0] * 100
            delta = f"{pct:+.1f}%"
        linhas.append(f"| {rotulo} | " + " | ".join(fmt.format(v) for v in vals)
                      + f" | {delta} |")
    return "\n".join(linhas)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("rodadas", nargs="+",
                   help="arquivo(s) ou pasta(s) de tripinfo (1 ou 2)")
    p.add_argument("--rotulo", default=None, help="nome da rodada A")
    p.add_argument("--rotulo2", default=None, help="nome da rodada B")
    args = p.parse_args()
    rotulos = [args.rotulo, args.rotulo2]
    nomes = [r or os.path.basename(c.rstrip("/"))
             for r, c in zip(rotulos + [None] * len(args.rodadas), args.rodadas)]
    dados = [(nome, carregar(caminho)) for nome, caminho in zip(nomes, args.rodadas)]
    print("\n" + tabela(dados) + "\n")
    if len(dados) == 2:
        a, b = dados
        melhora = a[1]["espera_total_s"] - b[1]["espera_total_s"]
        veredito = "MELHOROU" if melhora > 0 else "PIOROU" if melhora < 0 else "EMPATE"
        print(f"Veredito: {b[0]} {veredito} a espera total em {abs(melhora):,.0f} s-veh.\n")


if __name__ == "__main__":
    main()

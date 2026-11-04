"""Inicia o SUMO com os agentes de simulacoes/rotas/smos_agents.py via TraCI."""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ / "simulacoes" / "rotas"))

def garantir_dependencias():
    """Instala as bibliotecas SUMO com o mesmo Python que executa este script."""
    faltando = [nome for nome in ("sumolib", "traci") if importlib.util.find_spec(nome) is None]
    if faltando:
        requisitos = RAIZ / "requirements.txt"
        print(f"[SMOS] Instalando dependências SUMO ausentes ({', '.join(faltando)})...", flush=True)
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", str(requisitos)],
            check=True,
        )

garantir_dependencias()
import sumolib
import traci
from smos_agents import CentralAgent, LaneInfo, PhaseDefinition, TrafficLightAgent

CATEGORIAS = ("normal", "pico", "pico_chuva", "superpico")


def criar_agentes(conexao) -> dict[str, TrafficLightAgent]:
    """Extrai fases e movimentos reais, preservando índices e verdes da rede."""
    agentes = {}
    metadados = {}

    def faixa(lane_id):
        if lane_id not in metadados:
            edge_id = conexao.lane.getEdgeID(lane_id)
            nome = conexao.edge.getStreetName(edge_id).lower()
            metadados[lane_id] = LaneInfo(
                lane_id=lane_id,
                length=conexao.lane.getLength(lane_id),
                is_arterial="tancredo neves" in nome,
            )
        return metadados[lane_id]

    for tls_id in conexao.trafficlight.getIDList():
        programa_id = conexao.trafficlight.getProgram(tls_id)
        programas = conexao.trafficlight.getAllProgramLogics(tls_id)
        programa = next(p for p in programas if p.programID == programa_id)
        links = conexao.trafficlight.getControlledLinks(tls_id)
        lanes = {}
        destinos = {}
        for grupo in links:
            for entrada, saida, _ in grupo:
                lanes[entrada] = faixa(entrada)
                destinos.setdefault(entrada, set()).add(saida)
        # Cada agente tem metadados próprios, mesmo se uma faixa participar de
        # mais de um controlador de um cruzamento composto.
        lanes = {
            lid: LaneInfo(
                lane_id=lid, length=info.length, is_arterial=info.is_arterial,
                destination_lane_ids=tuple(sorted(destinos[lid])),
            )
            for lid, info in lanes.items()
        }
        fases = []
        for indice, fase in enumerate(programa.phases):
            if "y" in fase.state.lower() or not any(c in "gG" for c in fase.state):
                continue
            if len(fase.state) != len(links):
                raise ValueError(f"Número de sinais incompatível em {tls_id}, fase {indice}")
            ativas = sorted({
                link[0]
                for sinal, grupo in zip(fase.state, links)
                if sinal in "gG"
                for link in grupo
            })
            fases.append(PhaseDefinition(
                phase_index=indice,
                name=fase.name or f"fase_{indice}",
                active_lanes=ativas,
                is_main_avenue=any(lanes[lid].is_arterial for lid in ativas),
                signal_state=fase.state,
            ))
        if not fases:
            raise ValueError(f"Sem fases verdes utilizáveis no semáforo {tls_id}")
        # Respeita amarelos e intervalos de limpeza maiores já definidos na
        # rede; o agente exige pelo menos 3 s de amarelo e 1 s de vermelho.
        amarelo = max([3.0] + [p.duration for p in programa.phases if "y" in p.state.lower()])
        vermelho = max([1.0] + [p.duration for p in programa.phases if set(p.state) == {"r"}])
        agente = TrafficLightAgent(tls_id, fases, lanes, yellow_time=amarelo, all_red_time=vermelho)
        fase_atual = conexao.trafficlight.getPhase(tls_id)
        if fase_atual in {p.phase_index for p in fases}:
            agente.current_phase_index = fase_atual
        agente.initialize(conexao)
        agentes[tls_id] = agente
    if not agentes:
        raise ValueError("A rede não contém semáforos para os agentes SMOS.")
    return agentes


def rodar(cenario: Path, gui=False, duracao=None, saida=None, resumo=None):
    cfg = ET.parse(cenario).getroot()
    inicio = float(cfg.find("time/begin").get("value"))
    fim = float(cfg.find("time/end").get("value"))
    if duracao is not None:
        fim = min(fim, inicio + duracao)
    if fim <= inicio:
        raise ValueError("O fim da simulação deve ser posterior ao início.")
    if saida is None:
        saida = (cenario.parent / cfg.find("output/tripinfo-output").get("value")).resolve()
    saida = Path(saida).resolve()
    saida.parent.mkdir(parents=True, exist_ok=True)
    resumo = Path(resumo).resolve() if resumo else saida.with_suffix(".smos.json")
    resumo.parent.mkdir(parents=True, exist_ok=True)
    comando = [
        sumolib.checkBinary("sumo-gui" if gui else "sumo"),
        "-c", str(cenario), "--end", str(fim), "--threads", "6",
        "--tripinfo-output", str(saida), "--tripinfo-output.write-unfinished", "true",
        "--no-step-log", "true",
    ]
    if gui:
        comando += ["--start", "--quit-on-end"]
    conexao = None
    try:
        traci.start(comando, label="smos", doSwitch=False)
        conexao = traci.getConnection("smos")
        agentes = criar_agentes(conexao)
        central = CentralAgent(agentes)
        delta = conexao.simulation.getDeltaT()
        print(f"[SMOS] {cenario.name}: {len(agentes)} semáforos controlados pelos agentes.", flush=True)
        anterior = conexao.simulation.getTime()
        proximo_log = anterior + 60
        passos = 0
        while conexao.simulation.getTime() < fim - 1e-7:
            conexao.simulationStep()
            agora = conexao.simulation.getTime()
            central.step(agora - anterior, conexao)
            anterior = agora
            passos += 1
            if agora >= proximo_log - 1e-7:
                print(f"[SMOS] t={agora:.1f}s; trocas={sum(a.switch_count for a in agentes.values())}", flush=True)
                proximo_log += 60
        dados = {
            "cenario": cenario.name, "inicio": inicio, "fim": anterior,
            "passo": delta, "passos": passos,
            "semaforos_controlados": len(agentes),
            "trocas_por_semaforo": {tid: a.switch_count for tid, a in agentes.items()},
            "programas_finais": {tid: conexao.trafficlight.getProgram(tid) for tid in agentes},
            "tripinfo": str(saida),
        }
        resumo.write_text(json.dumps(dados, indent=2, ensure_ascii=False) + "\n")
        print(f"[SMOS] Concluído. Métricas: {saida}; resumo: {resumo}", flush=True)
        return dados
    finally:
        if conexao is not None:
            conexao.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    grupo = parser.add_mutually_exclusive_group()
    grupo.add_argument("--categoria", choices=CATEGORIAS, help="categoria de demanda (padrão: pico)")
    grupo.add_argument("--cenario", type=Path, help="arquivo .sumocfg específico")
    parser.add_argument("--gui", action="store_true", help="abre a janela SUMO e inicia os agentes")
    parser.add_argument("--duracao", type=float, help="limita a duração simulada em segundos")
    parser.add_argument("--saida", type=Path, help="arquivo XML de métricas tripinfo")
    parser.add_argument("--resumo", type=Path, help="arquivo JSON de execução dos agentes")
    args = parser.parse_args()
    if args.duracao is not None and (not math.isfinite(args.duracao) or args.duracao <= 0):
        parser.error("--duracao deve ser um número positivo e finito")
    cfg = (args.cenario or RAIZ / "simulacoes" / "configs" / f"{args.categoria or 'pico'}_smos.sumocfg").resolve()
    if not cfg.is_file():
        parser.error(f"Cenário não encontrado: {cfg}")
    try:
        rodar(cfg, args.gui, args.duracao, args.saida, args.resumo)
    except (ValueError, ET.ParseError, traci.TraCIException, traci.exceptions.FatalTraCIError, OSError) as erro:
        parser.exit(1, f"[SMOS] Erro: {erro}\n")
    except KeyboardInterrupt:
        parser.exit(130, "[SMOS] Simulação interrompida.\n")


if __name__ == "__main__":
    main()

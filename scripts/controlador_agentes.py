"""
================================================================================
ESQUELETO DO CONTROLADOR POR BUSCA E TOMADA DE DECISÃO (TraCI)
================================================================================
Integração Python + SUMO + TraCI: este script "assuma o volante" dos
semáforos da Av. Tancredo Neves, decidindo a fase de cada cruzamento
pela função de avaliação  f(n) = g(n) + h(n).

  - Estado inicial : situação medida no passo atual (filas, esperas, chegadas)
  - Ações possíveis: escolher qual fase (direção) fica verde em cada semáforo
  - Estado objetivo: minimizar a espera acumulada de todo o corredor

COMO USAR (com o SUMO instalado e no PATH):
  python scripts/controlador_agentes.py --cenario simulacoes/configs/pico.sumocfg
  python scripts/controlador_agentes.py --cenario simulacoes/configs/pico.sumocfg --gui

O que já funciona no esqueleto:
  - conexão TraCI, leitura de observáveis (g bruto, fila, veículos a caminho)
  - ciclo de simulação passo a passo e transições segura com amarelo
  - no estado atual TODA a lógica de decisão é "girar fases a cada
    CICLO_PADRAO segundos" (linha de base neutra), então ele roda do início
    ao fim; preencha os >>> TODO <<< para o algoritmo f(n) = g(n) + h(n).
================================================================================
"""

import argparse
import os
import sys

import traci  # pip install traci

# ==============================================================================
# 1. PARÂMETROS DO PROBLEMA DE BUSCA
# ==============================================================================
HORIZONTE_SEGUNDOS = 30.0   # janela de previsão da "onda de chegada" h(n)
MIN_DURACAO_FAZE = 5.0      # tempo mínimo de uma fase antes de trocar (s)
CICLO_PADRAO = 20.0         # placeholder: troca fixa a cada X s (substitua pelo f(n))
TEMPO_AMARELO = 3.0         # duração do estado de transição (s)
PASSO = 1.0                 # step-length usado no TraCI (sobrescreve o .sumocfg)
CUSTO_AMARELO = 0.5         # penalidade por desperdiçar uma troca de fase

# NÓS CONTROLADOS pelo agente (IDs dos tlLogic em semaforos_adaptativos.add.xml).
# Deixe vazio = o agente assume TODOS os semáforos encontrados na rede.
SEMATOROS_ALVO: list[str] = [
    # "10183354272", "1596290892", "1873112476", ...
]


# ==============================================================================
# 2. OBSERVAÇÃO DO AMBIENTE (estado a cada passo)
# ==============================================================================
def entradas_do_semaforo(tl_id: str) -> dict[int, list[str]]:
    """Mapeia fase -> FAIXAS (lanes) de aproximação que aquela fase atende.

    getControlledLanes devolve, por fase, as faixas de entrada controladas
    (ex.: '293254268#0_1' = aresta '293254268#0', faixa 1). É a unidade certa
    para medir fila: veículos param NA faixa, antes da linha de parada.
    Filtros: descarta faixas internas do cruzamento (começam com ':') e
    faixas de pedestre/caminhamento, que não têm consulta no domínio lane.
    """
    por_fase: dict[int, list[str]] = {}
    logics = traci.trafficlight.getCompleteRedYellowGreenDefinition(tl_id)
    n_fases = len(logics[0].getPhases()) if logics else 0
    controladas = traci.trafficlight.getControlledLanes(tl_id)[:n_fases]
    for fase, item in enumerate(controladas):
        candidatas = list(item) if isinstance(item, (list, tuple)) else [item]
        validas = []
        for faixa in candidatas:
            if not isinstance(faixa, str) or faixa.startswith(":"):
                continue
            try:
                traci.lane.getLastStepVehicleNumber(faixa)
                validas.append(faixa)
            except Exception:
                pass  # faixa de pedestre/inversa: inqueryável, ignora
        if validas:
            por_fase[fase] = sorted(validas)
    return por_fase


def medir_espera_acumulada(tl_id: str, fase: int,
                           mapa_fase_faixas: dict[int, list[str]]) -> float:
    """g(n): espera acumulada (s-veículo) dos carros JÁ PARADOS na entrada
    daquela fase. É o custo real incurred até agora — o 'g' do A*."""
    total = 0.0
    for faixa in mapa_fase_faixas.get(fase, []):
        for veh_id in traci.lane.getLastStepVehicleIDs(faixa):
            # TODO (seu algoritmo): ponderar por velocidade/posição se quiser.
            total += traci.vehicle.getWaitingTime(veh_id)
    return total


def medir_chegada_prevista(tl_id: str, fase: int,
                           mapa_fase_faixas: dict[int, list[str]]) -> float:
    """h(n): veículos que AINDA VÃO CHEGAR à linha de parada dentro do
    horizonte. Heurística: para cada carro na faixa, o que falta percorrer
    (comprimento da faixa - posição na faixa) dividido pela velocidade."""
    previstos = 0.0
    for faixa in mapa_fase_faixas.get(fase, []):
        comprimento = traci.lane.getLength(faixa)
        for veh_id in traci.lane.getLastStepVehicleIDs(faixa):
            restante = max(comprimento - traci.vehicle.getLanePosition(veh_id), 0.0)
            velocidade = max(traci.vehicle.getSpeed(veh_id), 0.1)
            tempo_de_viagem = restante / velocidade
            if tempo_de_viagem <= HORIZONTE_SEGUNDOS:
                # desconto: carro já quase chegando pesa quase 1; longe pesa menos
                previstos += 1.0 - (tempo_de_viagem / HORIZONTE_SEGUNDOS)
    # TODO (seu algoritmo): somar aqui a demanda ESTOCASTICA remanescente
    # (processo de Poisson com taxa lambda da faixa), não só os carros visíveis.
    return previstos


# ==============================================================================
# 3. FUNÇÃO DE AVALIAÇÃO E ESCOLHA  >>> AQUI ENTRA O SEU ALGORITMO <<<
# ==============================================================================
def avaliar_fase(tl_id: str, fase: int, g: float, h: float,
                 eh_fase_atual: bool) -> float:
    """f(n) = g(n) + h(n). Menor f => fase que menos soma espera se verde agora.

    Regras sugeridas para o SEU algoritmo (TODO 1):
      - trocar de fase custa TEMPO_AMARELO + perda de arranque: some um
        CUSTO_AMARELO quando a candidata NÃO é a fase atual
      - decisão só é válida com MIN_DURACAO_FAZE cumprida (já tratado antes)
    """
    return g + h


def escolher_fase(tl_id: str, mapa_fase_arestas: dict[int, list[str]],
                  fase_atual: int, tempo_na_fase: float) -> int:
    """Busca no espaço de ações: avalia f(n) de cada fase candidata.

    PLACEHOLDER ATUAL: roda as fases em ciclo fixo de CICLO_PADRAO segundos,
    sem usar o f(n) calculado — serve de linha de base NEGRA para comparar
    antes e depois do seu algoritmo.
    """
    if tempo_na_fase < MIN_DURACAO_FAZE:
        return fase_atual  # ainda não pode trocar (mínimo de segurança)

    candidatas = sorted(mapa_fase_arestas)
    if not candidatas:
        return fase_atual
    if fase_atual not in candidatas:
        return candidatas[0]  # programa trocou embaixo do agente: volta a uma válida
    for fase in candidatas:
        g = medir_espera_acumulada(tl_id, fase, mapa_fase_arestas)
        h = medir_chegada_prevista(tl_id, fase, mapa_fase_arestas)
        f = avaliar_fase(tl_id, fase, g, h, eh_fase_atual=(fase == fase_atual))
        # >>> TODO 1: guardar o MENOR f em vez de calcular e jogar fora. <<<
        # >>> TODO 2: decidir desempate e se o verde novo vale o custo da troca.<<<
        del f  # ainda não usado pelo placeholder
    if tempo_na_fase >= CICLO_PADRAO:
        prox = (candidatas.index(fase_atual) + 1) % len(candidatas)
        return candidatas[prox]
    return fase_atual


def estados_das_fases(tl_id: str) -> dict[int, str]:
    """Guarda a string de estado (GGGrrr...) de cada fase do programa original.
    Precisamos dela porque, após um setRedYellowGreenState de amarelo, o SUMO
    vira uma lógica ad-hoc de 1 fase e setPhase(indice) passaria a falhar."""
    logics = traci.trafficlight.getCompleteRedYellowGreenDefinition(tl_id)
    if not logics:
        return {}
    return {f: ph.state for f, ph in enumerate(logics[0].getPhases())}


def aplicar_fase(tl_id: str, fase_nova: int, fase_atual: int,
                 estados: dict[int, str]) -> int:
    """Transição segura: verde atual -> amarelo -> estado verde da fase nova.

    Usa sempre setRedYellowGreenState (string de estados) em vez de setPhase:
    setPhase exige que a fase exista na lógica ATUAL, que vira ad-hoc de 1 fase
    depois do amarelo manual.
    """
    if fase_nova == fase_atual or fase_nova not in estados:
        return fase_atual
    atual = traci.trafficlight.getRedYellowGreenState(tl_id)
    amarelo = "".join("y" if c in "Gg" else c for c in atual)
    traci.trafficlight.setRedYellowGreenState(tl_id, amarelo)
    for _ in range(int(TEMPO_AMARELO / PASSO)):
        traci.simulationStep()
    traci.trafficlight.setRedYellowGreenState(tl_id, estados[fase_nova])
    return fase_nova


# ==============================================================================
# 4. CICLO PRINCIPAL: estado inicial -> busca -> ações -> estado objetivo
# ==============================================================================
def iniciar(cenario: str, usar_gui: bool, saida: str) -> None:
    somador = "sumo" if not usar_gui else "sumo-gui"
    os.makedirs(os.path.dirname(os.path.abspath(saida)), exist_ok=True)
    # --tripinfo-output sobrescreve o do .sumocfg: resultados dos agentes vão
    # para uma pasta própria e nunca pisam nas rodadas antigas do grupo.
    traci.start([somador, "-c", cenario, "--threads", "6", "--step-length", str(PASSO),
                 "--time-to-teleport", "180", "--tripinfo-output", saida])


def rodar(cenario: str, usar_gui: bool, saida: str) -> None:
    iniciar(cenario, usar_gui, saida)
    alvos = SEMATOROS_ALVO or traci.trafficlight.getIDList()
    estado = {tl: {"mapa": entradas_do_semaforo(tl),
                   "estados": estados_das_fases(tl),
                   "fase": traci.trafficlight.getPhase(tl),
                   "tempo_na_fase": 0.0}
              for tl in alvos}
    print(f"[TraCI] {len(alvos)} semáforos sob controle dos agentes via TraCI.")

    try:
        while traci.simulation.getMinExpectedNumber() > 0:
            traci.simulationStep()
            for tl, s in estado.items():
                fase_antes = s["fase"]
                nova = escolher_fase(tl, s["mapa"], fase_antes, s["tempo_na_fase"])
                s["fase"] = aplicar_fase(tl, nova, fase_antes, s["estados"])
                s["tempo_na_fase"] = (s["tempo_na_fase"] + PASSO
                                      if s["fase"] == fase_antes else 0.0)
    finally:
        traci.close()
        print("[TraCI] simulação encerrada.")


def main() -> None:
    raiz = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    padrao = os.path.join(raiz, "simulacoes", "configs", "pico.sumocfg")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cenario", default=padrao,
                        help="caminho do .sumocfg (padrão: pico)")
    parser.add_argument("--gui", action="store_true",
                        help="abre o sumo-gui em vez do sumo headless")
    parser.add_argument("--saida", default=None,
                        help="arquivo tripinfo de saída "
                             "(padrão: simulacoes/outputs/agentes/<cenario>.xml)")
    args = parser.parse_args()
    if not os.path.exists(args.cenario):
        sys.exit(f"cenário não encontrado: {args.cenario}")
    nome = os.path.splitext(os.path.basename(args.cenario))[0]
    saida = args.saida or os.path.join(raiz, "simulacoes", "outputs", "agentes",
                                       f"{nome}.xml")
    rodar(args.cenario, args.gui, saida)


if __name__ == "__main__":
    main()

"""
benchmark/benchmark.py - Executor e Comparador 3x3 (Tempo Fixo vs. Inteligente SUMO vs. SMOS).

Exemplos de uso a partir da raiz do projeto:
  1. Teste rápido (1 seed, matriz 3x3):
     python3 -m benchmark.benchmark --cenarios cenarios --semaforos-sumo mapa/semaforos_adaptativos.add.xml --saida benchmark/resultados --num-seeds 1

  2. Validação estatística completa (10 seeds, média e desvio padrão):
     python3 -m benchmark.benchmark --cenarios cenarios --semaforos-sumo mapa/semaforos_adaptativos.add.xml --saida benchmark/resultados --num-seeds 10 --exp-nome validacao_10seeds

  3. Tuning com hiperparâmetros customizados e tag de experimento:
     python3 -m benchmark.benchmark --cenarios cenarios --semaforos-sumo mapa/semaforos_adaptativos.add.xml --saida benchmark/resultados --alpha 1.0 --beta 1.5 --gamma 20.0 --exp-nome ajuste_beta_gamma

  4. Visualizar 1 cenário e controlador no sumo-gui:
     python3 -m benchmark.benchmark --cenarios cenarios --semaforos-sumo mapa/semaforos_adaptativos.add.xml --gui --delay 40 --apenas-cenario medio --apenas-modo 3_Nossos_Agentes_SMOS
"""

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
import csv
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import multiprocessing
from pathlib import Path
import re
import statistics
from typing import Any, Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET

import traci

# Importação limpa de pacote Python (funciona ao rodar com python3 -m)
from agentes.smos_agentes import (
    CentralAgent,
    DegradationMode,
    LaneInfo,
    PhaseDefinition,
    TrafficLightAgent,
    eh_veiculo_emergencia,
)

PERFIS_CENARIOS: Dict[str, Dict[str, Any]] = {
    "1_Transito_Pequeno": {"arquivo": "cenario_pequeno.sumocfg", "lambda_art": 0.12, "lambda_transv": 0.05},
    "2_Transito_Medio": {"arquivo": "cenario_medio.sumocfg", "lambda_art": 0.28, "lambda_transv": 0.12},
    "3_Transito_Maximo": {"arquivo": "cenario_maximo.sumocfg", "lambda_art": 0.48, "lambda_transv": 0.22},
}

CONTROLADORES: List[str] = [
    "1_Tempo_Fixo",
    "2_Inteligente_SUMO",
    "3_Nossos_Agentes_SMOS",
]

SEEDS_PADRAO: List[int] = [42, 101, 202, 303, 404, 505, 606, 707, 808, 909]

# Cache em memória dos metadados estruturais de cada .net.xml já lido
_CACHE_METADADOS_REDE: Dict[Path, Dict[str, Dict[str, Any]]] = {}

# Hierarquia viária do OpenStreetMap/SUMO para classificação confiável de vias arteriais
_PESO_TIPO_VIA: Dict[str, int] = {
    "highway.motorway": 6,
    "highway.trunk": 5,
    "highway.primary": 4,
    "highway.primary_link": 3,
    "highway.secondary": 3,
    "highway.secondary_link": 2,
    "highway.tertiary": 2,
    "highway.tertiary_link": 1,
    "highway.residential": 1,
    "highway.unclassified": 1,
}


@dataclass
class SMOSParams:
    """Conjunto completo de hiperparâmetros dos agentes SMOS para tuning e versionamento."""

    alpha: float = 1.0
    beta: float = 1.2
    gamma: float = 15.0
    prediction_horizon_T: float = 15.0
    spillback_threshold: float = 0.80
    switch_margin: float = 10.0
    min_green_time: float = 10.0
    max_green_time: float = 60.0
    yellow_time: float = 3.0
    active_flow_bonus_per_vehicle: float = 8.0
    max_platoon_vehicles: int = 12
    idle_h_damping: float = 0.1
    emergency_green_wave_distance: float = 350.0
    emergency_green_wave_max_intersections: int = 3
    degradation_mode: str = DegradationMode.PROBABILISTIC.value
    fixed_time_arterial: float = 45.0
    fixed_time_cross: float = 25.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def carregar_params_de_json(caminho_json: Path) -> Dict[str, Any]:
    """Lê hiperparâmetros de um arquivo JSON (aceita raiz plana ou chave 'smos_params')."""
    dados = json.loads(caminho_json.read_text(encoding="utf-8"))
    if isinstance(dados, dict) and "smos_params" in dados and isinstance(dados["smos_params"], dict):
        return dados["smos_params"]
    if not isinstance(dados, dict):
        raise ValueError(f"Formato inválido em {caminho_json}: esperado objeto JSON.")
    return dados


def montar_smos_params(args: argparse.Namespace) -> SMOSParams:
    """
    Combina valores padrão -> arquivo JSON (--config, se fornecido) -> flags CLI explícitas.
    """
    valores = SMOSParams().to_dict()

    if args.config is not None:
        if not args.config.exists():
            raise FileNotFoundError(f"Arquivo de configuração não encontrado: {args.config}")
        do_json = carregar_params_de_json(args.config)
        for chave, valor in do_json.items():
            if chave in valores and valor is not None:
                valores[chave] = valor

    mapeamento_cli = {
        "alpha": args.alpha,
        "beta": args.beta,
        "gamma": args.gamma,
        "prediction_horizon_T": args.horizon_t,
        "spillback_threshold": args.spillback_threshold,
        "switch_margin": args.switch_margin,
        "min_green_time": args.min_green,
        "max_green_time": args.max_green,
        "yellow_time": args.yellow_time,
        "active_flow_bonus_per_vehicle": args.flow_bonus,
        "max_platoon_vehicles": args.max_platoon,
        "idle_h_damping": args.idle_h_damping,
        "emergency_green_wave_distance": args.green_wave_dist,
        "emergency_green_wave_max_intersections": args.green_wave_max_tls,
        "degradation_mode": args.degradation_mode,
        "fixed_time_arterial": args.fixed_arterial,
        "fixed_time_cross": args.fixed_cross,
    }
    for chave, valor in mapeamento_cli.items():
        if valor is not None:
            valores[chave] = valor

    # Valida modo de degradação
    valores["degradation_mode"] = DegradationMode(str(valores["degradation_mode"]).lower()).value
    return SMOSParams(**valores)


def resolver_seeds(args: argparse.Namespace) -> List[int]:
    """Resolve a lista de sementes aleatórias a partir de --seeds ou --num-seeds."""
    if args.seeds:
        seeds = [int(s.strip()) for s in args.seeds.split(",") if s.strip()]
        if not seeds:
            raise ValueError("Argumento --seeds não contém sementes válidas.")
        return seeds

    n = max(1, int(args.num_seeds))
    if n <= len(SEEDS_PADRAO):
        return SEEDS_PADRAO[:n]

    extras = [SEEDS_PADRAO[-1] + 101 * (i + 1) for i in range(n - len(SEEDS_PADRAO))]
    return SEEDS_PADRAO + extras


def localizar_net_do_sumocfg(caminho_cfg: Path) -> Optional[Path]:
    """Extrai o caminho absoluto do arquivo .net.xml referenciado em um .sumocfg."""
    try:
        raiz = ET.parse(str(caminho_cfg)).getroot()
        node_net = raiz.find("./input/net-file")
        if node_net is not None and node_net.get("value"):
            return (caminho_cfg.parent / node_net.get("value").strip()).resolve()
    except Exception:
        pass
    return None


def carregar_metadados_rede(caminho_net: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """
    Lê uma única vez o .net.xml e extrai nome, tipo viário, prioridade e número de
    faixas veiculares por edge_id para classificação confiável de vias arteriais.
    """
    if caminho_net is None or not caminho_net.exists():
        return {}

    chave = caminho_net.resolve()
    if chave in _CACHE_METADADOS_REDE:
        return _CACHE_METADADOS_REDE[chave]

    metadados: Dict[str, Dict[str, Any]] = {}
    try:
        for _event, elem in ET.iterparse(str(chave), events=("end",)):
            if elem.tag == "edge":
                func = elem.get("function", "")
                edge_id = elem.get("id", "")
                if edge_id and func not in ("internal", "crossing", "walkingarea"):
                    num_veh_lanes = 0
                    for lane_el in elem.findall("lane"):
                        allow = set((lane_el.get("allow") or "").split())
                        disallow = set((lane_el.get("disallow") or "").split())
                        if allow and "passenger" not in allow and "emergency" not in allow:
                            continue
                        if not allow and "passenger" in disallow and "emergency" in disallow:
                            continue
                        num_veh_lanes += 1

                    try:
                        prioridade = int(elem.get("priority", "0"))
                    except ValueError:
                        prioridade = 0

                    metadados[edge_id] = {
                        "name": (elem.get("name") or "").strip(),
                        "type": (elem.get("type") or "").strip(),
                        "priority": prioridade,
                        "num_veh_lanes": num_veh_lanes,
                    }
                elem.clear()
    except Exception:
        metadados = {}

    _CACHE_METADADOS_REDE[chave] = metadados
    return metadados


def eh_faixa_veicular(traci_conn: Any, lane_id: str) -> bool:
    """
    Verifica se a faixa aceita veículos motorizados (passenger/emergency),
    removendo faixas internas, calçadas, travessias de pedestres e ciclovias exclusivas.
    """
    if not lane_id or lane_id.startswith(":") or "_w" in lane_id or "_c" in lane_id:
        return False

    try:
        allowed = set(traci_conn.lane.getAllowed(lane_id))
        disallowed = set(traci_conn.lane.getDisallowed(lane_id))
    except Exception:
        return True

    if allowed:
        return "passenger" in allowed or "emergency" in allowed
    return not ("passenger" in disallowed and "emergency" in disallowed)


def _extrair_edge_id(traci_conn: Any, lane_id: str) -> str:
    try:
        return str(traci_conn.lane.getEdgeID(lane_id))
    except Exception:
        return lane_id.rsplit("_", 1)[0] if "_" in lane_id else lane_id


def _pontuar_arterial_faixa(
    traci_conn: Any,
    lane_id: str,
    metadados_edges: Dict[str, Dict[str, Any]],
) -> Tuple[bool, float]:
    """
    Avalia se uma faixa pertence ao corredor arterial com base nos metadados reais da rede:
      - Nome da via contendo 'tancredo' (Av. Tancredo Neves -> arterial garantida);
      - Hierarquia viária (highway.primary/trunk/secondary), prioridade, número de faixas
        veiculares e nome contendo 'avenida'.
    Retorna (eh_tancredo_explicita, score_hierarquico).
    """
    edge_id = _extrair_edge_id(traci_conn, lane_id)
    meta = metadados_edges.get(edge_id, {})
    nome = str(meta.get("name", "")).lower()
    tipo = str(meta.get("type", ""))
    prioridade = int(meta.get("priority", 0))
    num_lanes = int(meta.get("num_veh_lanes", 1))

    if "tancredo" in nome:
        return True, 1000.0 + prioridade * 10.0 + num_lanes

    peso_tipo = _PESO_TIPO_VIA.get(tipo, 0)
    bonus_avenida = 25.0 if ("avenida" in nome or nome.startswith("av.") or nome.startswith("av ")) else 0.0
    score = (peso_tipo * 20.0) + (prioridade * 2.0) + (num_lanes * 5.0) + bonus_avenida

    # Fallback se o .net.xml não tiver metadados para esta edge
    if not meta:
        try:
            vel = float(traci_conn.lane.getMaxSpeed(lane_id))
            score = vel
        except Exception:
            score = 0.0

    return False, score


def _selecionar_faixa_destino_spillback(
    traci_conn: Any,
    lane_id: str,
    links_do_idx: Optional[List[Tuple[str, str, str]]] = None,
) -> Optional[str]:
    """
    Mapeia de forma confiável a faixa de destino principal para cálculo de Queue Spillback:
    inspeciona traci.lane.getLinks(lane_id) e prioriza o movimento reto ('s'), com fallback
    para curvas ('r'/'l') ou outros links veiculares não internos.
    """
    candidatos: List[Tuple[int, str]] = []
    prioridade_direcao = {"s": 0, "S": 0, "r": 1, "R": 1, "l": 2, "L": 2}

    try:
        links_faixa = traci_conn.lane.getLinks(lane_id)
        for info_link in links_faixa:
            dest_lane = str(info_link[0]) if len(info_link) > 0 else ""
            direcao = str(info_link[6]) if len(info_link) > 6 else ""
            # No TraCI, lane.getLinks retorna tupla de 8 elementos:
            # (approachedLane, hasPrio, isOpen, hasFoe, approachedInternal, state, direction, length)
            if dest_lane and eh_faixa_veicular(traci_conn, dest_lane):
                prio = prioridade_direcao.get(direcao, 3)
                candidatos.append((prio, dest_lane))
    except Exception:
        pass

    if candidatos:
        candidatos.sort(key=lambda item: item[0])
        return candidatos[0][1]

    # Fallback usando getControlledLinks caso getLinks não tenha retornado destino veicular
    if links_do_idx:
        for tupla_link in links_do_idx:
            if len(tupla_link) >= 2:
                cand_dest = str(tupla_link[1])
                if cand_dest and eh_faixa_veicular(traci_conn, cand_dest):
                    return cand_dest

    return None


def ativar_programa_adaptativo_sumo(traci_conn: Any) -> None:
    """
    Ativa o programa 'adaptativo_smtt' carregado do arquivo XML,
    mas antes verifica se o semáforo possui essa lógica cadastrada.
    """
    for tl_id in traci_conn.trafficlight.getIDList():
        # Lista os IDs de todos os programas disponíveis para este cruzamento
        programas_disponiveis = [p.programID for p in traci_conn.trafficlight.getAllProgramLogics(tl_id)]

        # Só solicita a troca se o XML cobriu este cruzamento
        if "adaptativo_smtt" in programas_disponiveis:
            try:
                traci_conn.trafficlight.setProgram(tl_id, "adaptativo_smtt")
            except Exception:
                pass


def instanciar_agentes_smos(
    traci_conn: Any,
    lambda_art: float,
    lambda_transv: float,
    smos_params: SMOSParams,
    metadados_edges: Optional[Dict[str, Dict[str, Any]]] = None,
) -> CentralAgent:
    """
    Constrói dinamicamente os agentes locais (TrafficLightAgent) e a Central (CentralAgent)
    a partir da topologia real da rede carregada no SUMO.
    """
    metadados_edges = metadados_edges or {}
    agentes_semaforo: Dict[str, TrafficLightAgent] = {}

    for tl_id in traci_conn.trafficlight.getIDList():
        logicas = traci_conn.trafficlight.getAllProgramLogics(tl_id)
        if not logicas:
            continue

        programa_padrao = logicas[0]
        links_controlados = traci_conn.trafficlight.getControlledLinks(tl_id)
        faixas_controladas = traci_conn.trafficlight.getControlledLanes(tl_id)

        # 1. Coleta faixas veiculares válidas e pontua hierarquia arterial de cada uma
        faixas_veiculares_indices: Dict[str, List[int]] = {}
        scores_arterial: Dict[str, Tuple[bool, float]] = {}

        for idx_link, lane_id in enumerate(faixas_controladas):
            if not eh_faixa_veicular(traci_conn, lane_id):
                continue
            faixas_veiculares_indices.setdefault(lane_id, []).append(idx_link)
            if lane_id not in scores_arterial:
                scores_arterial[lane_id] = _pontuar_arterial_faixa(traci_conn, lane_id, metadados_edges)

        if not faixas_veiculares_indices:
            continue

        # Determina limiar arterial específico do cruzamento com base nos metadados reais
        alguma_tancredo = any(eh_tanc for eh_tanc, _ in scores_arterial.values())
        max_score_cruz = max(sc for _, sc in scores_arterial.values())
        min_score_cruz = min(sc for _, sc in scores_arterial.values())

        mapa_faixas: Dict[str, LaneInfo] = {}
        for lane_id, indices_link in faixas_veiculares_indices.items():
            try:
                comprimento = float(traci_conn.lane.getLength(lane_id))
            except Exception:
                comprimento = 100.0

            links_do_idx = (
                links_controlados[indices_link[0]]
                if indices_link and indices_link[0] < len(links_controlados)
                else None
            )
            destino_id = _selecionar_faixa_destino_spillback(traci_conn, lane_id, links_do_idx)

            eh_tancredo, score_faixa = scores_arterial[lane_id]
            if alguma_tancredo:
                eh_arterial = eh_tancredo
            elif max_score_cruz - min_score_cruz >= 10.0:
                eh_arterial = score_faixa >= (max_score_cruz - 5.0)
            else:
                # Cruzamento homogêneo sem distinção hierárquica clara: usa tipo primary/secondary
                edge_id = _extrair_edge_id(traci_conn, lane_id)
                tipo_edge = metadados_edges.get(edge_id, {}).get("type", "")
                eh_arterial = tipo_edge in ("highway.motorway", "highway.trunk", "highway.primary", "highway.secondary")

            mapa_faixas[lane_id] = LaneInfo(
                lane_id=lane_id,
                length=comprimento,
                is_arterial=eh_arterial,
                destination_lane_id=destino_id,
                arrival_rate_lambda=lambda_art if eh_arterial else lambda_transv,
            )

        # 2. Mapeia fases verdes veiculares deduplicadas (ignora sub-fases de clearing de pedestres)
        fases_verdes: List[PhaseDefinition] = []
        conjuntos_vistos: Dict[frozenset[str], int] = {}

        for idx_fase, fase in enumerate(programa_padrao.phases):
            estado_str = fase.state
            if ("G" in estado_str or "g" in estado_str) and ("y" not in estado_str.lower()):
                faixas_ativas: set[str] = set()
                links_ativos: List[int] = []
                for idx_char, char_cor in enumerate(estado_str):
                    if (
                        char_cor in ("G", "g")
                        and idx_char < len(faixas_controladas)
                        and faixas_controladas[idx_char] in mapa_faixas
                    ):
                        faixas_ativas.add(faixas_controladas[idx_char])
                        links_ativos.append(idx_char)

                if not faixas_ativas:
                    continue

                chave_faixas = frozenset(faixas_ativas)
                if chave_faixas in conjuntos_vistos:
                    # Evita duplicar fase de pedestrian clearing que mantém os mesmos carros no verde
                    continue
                conjuntos_vistos[chave_faixas] = idx_fase

                idx_amarelo = None
                for offset in range(1, len(programa_padrao.phases)):
                    prox_idx = (idx_fase + offset) % len(programa_padrao.phases)
                    if "y" in programa_padrao.phases[prox_idx].state.lower():
                        idx_amarelo = prox_idx
                        break

                qtd_arteriais = sum(1 for l_id in faixas_ativas if mapa_faixas[l_id].is_arterial)
                eh_avenida_principal = qtd_arteriais > 0 and (qtd_arteriais * 2 >= len(faixas_ativas))

                fases_verdes.append(
                    PhaseDefinition(
                        phase_index=idx_fase,
                        name=f"Fase_{idx_fase}" + ("_Arterial" if eh_avenida_principal else "_Transversal"),
                        active_lanes=sorted(faixas_ativas),
                        is_main_avenue=eh_avenida_principal,
                        yellow_phase_index=idx_amarelo,
                        active_link_indices=links_ativos,
                    )
                )

        if fases_verdes and mapa_faixas:
            agentes_semaforo[tl_id] = TrafficLightAgent(
                intersection_id=tl_id,
                phases=fases_verdes,
                lanes=mapa_faixas,
                min_green_time=smos_params.min_green_time,
                max_green_time=smos_params.max_green_time,
                yellow_time=smos_params.yellow_time,
                degradation_mode=smos_params.degradation_mode,
            )

    central = CentralAgent(
        intersections=agentes_semaforo,
        alpha=smos_params.alpha,
        beta=smos_params.beta,
        gamma=smos_params.gamma,
        prediction_horizon_T=smos_params.prediction_horizon_T,
        spillback_threshold=smos_params.spillback_threshold,
        switch_margin=smos_params.switch_margin,
        active_flow_bonus_per_vehicle=smos_params.active_flow_bonus_per_vehicle,
        max_platoon_vehicles=smos_params.max_platoon_vehicles,
        idle_h_damping=smos_params.idle_h_damping,
        emergency_green_wave_distance=smos_params.emergency_green_wave_distance,
        emergency_green_wave_max_intersections=smos_params.emergency_green_wave_max_intersections,
        degradation_mode=smos_params.degradation_mode,
        fixed_time_arterial=smos_params.fixed_time_arterial,
        fixed_time_cross=smos_params.fixed_time_cross,
    )
    # Trava imediatamente as durações nativas do SUMO para garantir controle exclusivo
    central.initialize(traci_conn)
    return central


def ler_additional_do_sumocfg(caminho_cfg: Path) -> List[str]:
    """
    Lê os additional-files já declarados dentro do .sumocfg para não perder os bairros
    quando precisarmos passar o arquivo de semáforos adaptativos via linha de comando (-a).
    """
    raiz = ET.parse(str(caminho_cfg)).getroot()
    node_add = raiz.find("./input/additional-files")
    if node_add is None or not node_add.get("value"):
        return []
    pasta_cfg = caminho_cfg.parent
    return [str((pasta_cfg / item.strip()).resolve()) for item in node_add.get("value").split(",")]


def ler_xml_tripinfo(caminho_xml: Path) -> Dict[str, Any]:
    """
    Extrai métricas completas do tripinfo.xml, separando veículos concluídos (throughput)
    de veículos inacabados (evitando distorção na duração média de viagem), unificando
    o filtro de emergências e extraindo consumo médio de combustível e CO2.
    """
    vazio: Dict[str, Any] = {
        "veiculos_iniciados": 0,
        "veiculos_concluidos": 0,
        "veiculos_inacabados": 0,
        "taxa_conclusao_pct": 0.0,
        "espera_media_s": 0.0,
        "viagem_media_s": 0.0,
        "timeloss_medio_s": 0.0,
        "emergencia_s": 0.0,
        "emergencias_concluidas": 0,
        "combustivel_medio_g": 0.0,
        "co2_medio_g": 0.0,
    }
    if not caminho_xml.exists():
        return vazio

    raiz = ET.parse(str(caminho_xml)).getroot()

    esperas_todos: List[float] = []
    perdas_todos: List[float] = []
    duracoes_concluidos: List[float] = []
    emergencias_concluidas: List[float] = []
    emergencias_todas: List[float] = []
    combustiveis_g: List[float] = []
    co2_g: List[float] = []

    concluidos = 0
    inacabados = 0

    for trip in raiz.findall("tripinfo"):
        v_id = trip.get("id", "")
        v_type = trip.get("vType", "")
        arrival = float(trip.get("arrival", "-1.0"))
        vaporized = (trip.get("vaporized", "") or "").strip().lower()
        duracao = float(trip.get("duration", "0.0"))
        espera = float(trip.get("waitingTime", "0.0"))
        perda = float(trip.get("timeLoss", "0.0"))

        esperas_todos.append(espera)
        perdas_todos.append(perda)

        foi_concluido = arrival >= 0.0 and vaporized != "end"
        if foi_concluido:
            concluidos += 1
            duracoes_concluidos.append(duracao)
        else:
            inacabados += 1

        if eh_veiculo_emergencia(vehicle_id=v_id, vehicle_type=v_type):
            emergencias_todas.append(duracao)
            if foi_concluido:
                emergencias_concluidas.append(duracao)

        # Extração de emissões (<emissions fuel_abs="..." CO2_abs="..."/> em mg no SUMO 1.12+)
        emiss = trip.find("emissions")
        if emiss is not None:
            fuel_mg = float(emiss.get("fuel_abs", "0.0"))
            co2_mg = float(emiss.get("CO2_abs", "0.0"))
            combustiveis_g.append(fuel_mg / 1000.0)
            co2_g.append(co2_mg / 1000.0)

    total_iniciados = len(esperas_todos)
    if total_iniciados == 0:
        return vazio

    # Usa viagens concluídas para duração média (evita distorção por viagens truncadas ao fim do horizonte)
    viagem_media = (
        sum(duracoes_concluidos) / len(duracoes_concluidos)
        if duracoes_concluidos
        else 0.0
    )

    if emergencias_concluidas:
        emergencia_media = sum(emergencias_concluidas) / len(emergencias_concluidas)
    elif emergencias_todas:
        emergencia_media = sum(emergencias_todas) / len(emergencias_todas)
    else:
        emergencia_media = 0.0

    return {
        "veiculos_iniciados": total_iniciados,
        "veiculos_concluidos": concluidos,
        "veiculos_inacabados": inacabados,
        "taxa_conclusao_pct": (100.0 * concluidos / total_iniciados) if total_iniciados > 0 else 0.0,
        "espera_media_s": sum(esperas_todos) / total_iniciados,
        "viagem_media_s": viagem_media,
        "timeloss_medio_s": sum(perdas_todos) / total_iniciados,
        "emergencia_s": emergencia_media,
        "emergencias_concluidas": len(emergencias_concluidas),
        "combustivel_medio_g": (sum(combustiveis_g) / len(combustiveis_g)) if combustiveis_g else 0.0,
        "co2_medio_g": (sum(co2_g) / len(co2_g)) if co2_g else 0.0,
    }


def rodar_simulacao(
    nome_cenario: str,
    caminho_cfg: Path,
    lambda_art: float,
    lambda_transv: float,
    nome_controlador: str,
    pasta_xmls: Path,
    arq_semaforos_sumo: Optional[Path],
    usar_gui: bool,
    delay_ms: int,
    duracao_max: float,
    seed: int,
    smos_params: SMOSParams,
    mostrar_progresso: bool = True,
) -> Dict[str, Any]:
    pasta_xmls.mkdir(parents=True, exist_ok=True)
    prefixo = f"{nome_cenario}__{nome_controlador}__seed{seed}"
    arq_tripinfo = pasta_xmls / f"tripinfo_{prefixo}.xml"
    arq_summary = pasta_xmls / f"summary_{prefixo}.xml"

    caminho_net = localizar_net_do_sumocfg(caminho_cfg)
    metadados_edges = (
        carregar_metadados_rede(caminho_net)
        if nome_controlador == "3_Nossos_Agentes_SMOS"
        else {}
    )

    binario = "sumo-gui" if usar_gui else "sumo"
    cmd = [
        binario,
        "-c",
        str(caminho_cfg),
        "--seed",
        str(seed),
        "--device.emissions.probability",
        "1.0",
        "--tripinfo-output",
        str(arq_tripinfo),
        "--summary-output",
        str(arq_summary),
        "--tripinfo-output.write-unfinished",
        "true",
        "--no-step-log",
        "true",
        "--no-warnings",
        "true",
    ]

    if nome_controlador == "2_Inteligente_SUMO" and arq_semaforos_sumo and arq_semaforos_sumo.exists():
        adicionais = ler_additional_do_sumocfg(caminho_cfg)
        adicionais.append(str(arq_semaforos_sumo.resolve()))
        cmd.extend(["-a", ",".join(adicionais)])

    if usar_gui:
        cmd.extend(["--start", "true", "--delay", str(delay_ms)])

    print(f" -> Rodando [{nome_cenario}] | [{nome_controlador}] | seed={seed}...")
    traci.start(cmd)

    central_smos: Optional[CentralAgent] = None
    if nome_controlador == "2_Inteligente_SUMO":
        ativar_programa_adaptativo_sumo(traci)
    elif nome_controlador == "3_Nossos_Agentes_SMOS":
        central_smos = instanciar_agentes_smos(
            traci_conn=traci,
            lambda_art=lambda_art,
            lambda_transv=lambda_transv,
            smos_params=smos_params,
            metadados_edges=metadados_edges,
        )

    # Filtra rigorosamente apenas faixas veiculares (remove pedestres, ciclovias e internas)
    faixas_monitoradas = {
        l_id
        for tl_id in traci.trafficlight.getIDList()
        for l_id in traci.trafficlight.getControlledLanes(tl_id)
        if eh_faixa_veicular(traci, l_id)
    }

    delta_t = float(traci.simulation.getDeltaT())
    proxima_amostra_fila = 0.0
    proximo_progresso = 0.0
    soma_filas_passo = 0.0
    amostras_fila = 0

    try:
        # Critério de parada baseado no tempo simulado real (independente do step-length)
        while traci.simulation.getMinExpectedNumber() > 0 and traci.simulation.getTime() < duracao_max:
            traci.simulationStep()

            if nome_controlador == "3_Nossos_Agentes_SMOS" and central_smos is not None:
                central_smos.step(delta_t, traci)

            tempo_atual = float(traci.simulation.getTime())
            if mostrar_progresso and tempo_atual >= proximo_progresso:
                pct = min(100.0, 100.0 * tempo_atual / duracao_max)
                print(f"\r    Progresso: {pct:5.1f}% ({tempo_atual:.0f}/{duracao_max:.0f}s)", end="", flush=True)
                proximo_progresso = tempo_atual + 10.0
            if tempo_atual >= proxima_amostra_fila:
                soma_filas_passo += sum(
                    traci.lane.getLastStepHaltingNumber(l_id) for l_id in faixas_monitoradas
                )
                amostras_fila += 1
                proxima_amostra_fila = tempo_atual + 15.0
    except traci.exceptions.FatalTraCIError:
        print(" [Aviso] Janela fechada manualmente durante a execução.")
    finally:
        if mostrar_progresso:
            print()
        try:
            traci.close()
        except Exception:
            pass

    fila_media = (soma_filas_passo / amostras_fila) if amostras_fila > 0 else 0.0
    metricas = ler_xml_tripinfo(arq_tripinfo)
    metricas.update(
        {
            "cenario": nome_cenario,
            "controlador": nome_controlador,
            "seed": seed,
            "fila_media_veic": fila_media,
        }
    )
    return metricas


METRICAS_NUMERICAS: List[str] = [
    "veiculos_iniciados",
    "veiculos_concluidos",
    "veiculos_inacabados",
    "taxa_conclusao_pct",
    "espera_media_s",
    "viagem_media_s",
    "timeloss_medio_s",
    "fila_media_veic",
    "emergencia_s",
    "combustivel_medio_g",
    "co2_medio_g",
]


def agregar_resultados_por_par(resultados_individuais: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Agrega execuções com múltiplas sementes calculando média e desvio padrão (amostral)
    para cada métrica em cada combinação (cenário, controlador).
    """
    grupos: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    ordem_chaves: List[Tuple[str, str]] = []

    for r in resultados_individuais:
        chave = (str(r["cenario"]), str(r["controlador"]))
        if chave not in grupos:
            grupos[chave] = []
            ordem_chaves.append(chave)
        grupos[chave].append(r)

    agregados: List[Dict[str, Any]] = []
    for cenario, controlador in ordem_chaves:
        itens = grupos[(cenario, controlador)]
        linha: Dict[str, Any] = {
            "cenario": cenario,
            "controlador": controlador,
            "num_seeds": len(itens),
        }
        for metrica in METRICAS_NUMERICAS:
            vals = [float(item.get(metrica, 0.0)) for item in itens]
            media = statistics.mean(vals) if vals else 0.0
            dp = statistics.stdev(vals) if len(vals) > 1 else 0.0
            linha[f"{metrica}_media"] = media
            linha[f"{metrica}_dp"] = dp
        agregados.append(linha)

    return agregados


def _sanitizar_tag(tag: Optional[str]) -> str:
    if not tag:
        return ""
    limpa = re.sub(r"[^a-zA-Z0-9_-]+", "_", tag.strip()).strip("_")
    return limpa[:48]


def salvar_e_imprimir(
    resultados_individuais: List[Dict[str, Any]],
    pasta_saida_raiz: Path,
    pasta_rodada: Path,
    exp_id: str,
    data_hora_iso: str,
    smos_params: SMOSParams,
    seeds: List[int],
    duracao_max: float,
    exp_nome: str,
    observacao: str,
) -> Path:
    """
    Salva:
      1. parametros_utilizados.json na pasta da rodada;
      2. resultados_detalhados_seeds.csv (sempre, ou quando N > 1) e comparativo_final_3x3.csv;
      3. Cópia do comparativo mais recente em <pasta_saida_raiz>/comparativo_final_3x3.csv;
      4. Append no arquivo mestre <pasta_saida_raiz>/historico_experimentos.csv.
    """
    multi_seed = len(seeds) > 1

    # 1. Salva resultados individuais por execução (seed)
    campos_individuais = [
        "cenario",
        "controlador",
        "seed",
        "veiculos_iniciados",
        "veiculos_concluidos",
        "veiculos_inacabados",
        "taxa_conclusao_pct",
        "espera_media_s",
        "viagem_media_s",
        "timeloss_medio_s",
        "fila_media_veic",
        "emergencia_s",
        "emergencias_concluidas",
        "combustivel_medio_g",
        "co2_medio_g",
    ]
    caminho_detalhado = pasta_rodada / "resultados_detalhados_seeds.csv"
    with open(caminho_detalhado, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=campos_individuais)
        writer.writeheader()
        for linha in resultados_individuais:
            writer.writerow(
                {k: f"{linha[k]:.2f}" if isinstance(linha[k], float) else linha[k] for k in campos_individuais}
            )

    # 2. Salva comparativo final (1 seed -> direto; N > 1 -> agregado com média e DP)
    caminho_comparativo = pasta_rodada / "comparativo_final_3x3.csv"
    caminho_comparativo_raiz = pasta_saida_raiz / "comparativo_final_3x3.csv"

    if multi_seed:
        agregados = agregar_resultados_por_par(resultados_individuais)
        campos_agg = ["cenario", "controlador", "num_seeds"]
        for m in METRICAS_NUMERICAS:
            campos_agg.extend([f"{m}_media", f"{m}_dp"])

        for destino_csv in (caminho_comparativo, caminho_comparativo_raiz):
            with open(destino_csv, mode="w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=campos_agg)
                writer.writeheader()
                for linha in agregados:
                    writer.writerow(
                        {k: f"{linha[k]:.2f}" if isinstance(linha[k], float) else linha[k] for k in campos_agg}
                    )
        _imprimir_tabela_agregada(agregados)
    else:
        for destino_csv in (caminho_comparativo, caminho_comparativo_raiz):
            with open(destino_csv, mode="w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=campos_individuais)
                writer.writeheader()
                for linha in resultados_individuais:
                    writer.writerow(
                        {k: f"{linha[k]:.2f}" if isinstance(linha[k], float) else linha[k] for k in campos_individuais}
                    )
        _imprimir_tabela_simples(resultados_individuais)

    # 3. Salva parametros_utilizados.json na pasta da rodada
    meta_experimento = {
        "exp_id": exp_id,
        "data_hora": data_hora_iso,
        "exp_nome": exp_nome,
        "observacao": observacao,
        "seeds": seeds,
        "num_seeds": len(seeds),
        "duracao_max_s": duracao_max,
        "cenarios_executados": sorted({str(r["cenario"]) for r in resultados_individuais}),
        "controladores_executados": sorted({str(r["controlador"]) for r in resultados_individuais}),
        "smos_params": smos_params.to_dict(),
    }
    arq_params = pasta_rodada / "parametros_utilizados.json"
    arq_params.write_text(json.dumps(meta_experimento, indent=2, ensure_ascii=False), encoding="utf-8")

    # 4. Append no arquivo mestre historico_experimentos.csv
    _atualizar_historico_experimentos(
        pasta_saida_raiz=pasta_saida_raiz,
        caminho_comparativo=caminho_comparativo,
        exp_id=exp_id,
        data_hora_iso=data_hora_iso,
        exp_nome=exp_nome,
        observacao=observacao,
        smos_params=smos_params,
        seeds=seeds,
        duracao_max=duracao_max,
        resultados_individuais=resultados_individuais,
    )

    print(f"Pasta da rodada       : {pasta_rodada}")
    print(f"Parâmetros salvos em  : {arq_params}")
    print(f"Comparativo CSV em    : {caminho_comparativo}")
    print(f"Histórico mestre em   : {pasta_saida_raiz / 'historico_experimentos.csv'}\n")
    return caminho_comparativo


def _atualizar_historico_experimentos(
    pasta_saida_raiz: Path,
    caminho_comparativo: Path,
    exp_id: str,
    data_hora_iso: str,
    exp_nome: str,
    observacao: str,
    smos_params: SMOSParams,
    seeds: List[int],
    duracao_max: float,
    resultados_individuais: List[Dict[str, Any]],
) -> None:
    """Registra (append) cada rodada no arquivo mestre historico_experimentos.csv."""
    arq_historico = pasta_saida_raiz / "historico_experimentos.csv"
    existe = arq_historico.exists()

    # Calcula resumo focado no controlador SMOS (ou média global se SMOS não foi rodado)
    linhas_smos = [r for r in resultados_individuais if r["controlador"] == "3_Nossos_Agentes_SMOS"]
    base_resumo = linhas_smos if linhas_smos else resultados_individuais

    def _media_campo(campo: str) -> float:
        vals = [float(x.get(campo, 0.0)) for x in base_resumo]
        return statistics.mean(vals) if vals else 0.0

    params_dict = smos_params.to_dict()
    linha_hist: Dict[str, Any] = {
        "exp_id": exp_id,
        "data_hora": data_hora_iso,
        "exp_nome": exp_nome,
        "observacao": observacao,
        "alpha": params_dict["alpha"],
        "beta": params_dict["beta"],
        "gamma": params_dict["gamma"],
        "prediction_horizon_T": params_dict["prediction_horizon_T"],
        "spillback_threshold": params_dict["spillback_threshold"],
        "switch_margin": params_dict["switch_margin"],
        "min_green_time": params_dict["min_green_time"],
        "max_green_time": params_dict["max_green_time"],
        "yellow_time": params_dict["yellow_time"],
        "active_flow_bonus_per_vehicle": params_dict["active_flow_bonus_per_vehicle"],
        "max_platoon_vehicles": params_dict["max_platoon_vehicles"],
        "idle_h_damping": params_dict["idle_h_damping"],
        "emergency_green_wave_distance": params_dict["emergency_green_wave_distance"],
        "emergency_green_wave_max_intersections": params_dict["emergency_green_wave_max_intersections"],
        "degradation_mode": params_dict["degradation_mode"],
        "fixed_time_arterial": params_dict["fixed_time_arterial"],
        "fixed_time_cross": params_dict["fixed_time_cross"],
        "num_seeds": len(seeds),
        "seeds": ";".join(str(s) for s in seeds),
        "duracao_max_s": duracao_max,
        "cenarios": ";".join(sorted({str(r["cenario"]) for r in resultados_individuais})),
        "smos_espera_media_s": f"{_media_campo('espera_media_s'):.2f}",
        "smos_viagem_media_s": f"{_media_campo('viagem_media_s'):.2f}",
        "smos_timeloss_medio_s": f"{_media_campo('timeloss_medio_s'):.2f}",
        "smos_fila_media_veic": f"{_media_campo('fila_media_veic'):.2f}",
        "smos_taxa_conclusao_pct": f"{_media_campo('taxa_conclusao_pct'):.2f}",
        "smos_emergencia_s": f"{_media_campo('emergencia_s'):.2f}",
        "smos_combustivel_medio_g": f"{_media_campo('combustivel_medio_g'):.2f}",
        "smos_co2_medio_g": f"{_media_campo('co2_medio_g'):.2f}",
        "csv_detalhado": str(caminho_comparativo.relative_to(pasta_saida_raiz)),
    }

    campos = list(linha_hist.keys())
    with open(arq_historico, mode="a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=campos)
        if not existe:
            writer.writeheader()
        writer.writerow(linha_hist)


def _imprimir_tabela_simples(resultados: List[Dict[str, Any]]) -> None:
    largura = 152
    print("\n" + "=" * largura)
    print("MATRIZ COMPARATIVA 3x3: AV. TANCREDO NEVES (ARACAJU-SE)")
    print("=" * largura)
    print(
        f"{'Cenário':<18} | {'Controlador':<22} | {'Inic.':>5} | {'Concl.':>6} | {'Inac.':>5} | "
        f"{'Espera(s)':>9} | {'Viagem(s)':>9} | {'Loss(s)':>8} | {'Fila':>6} | "
        f"{'Emerg.(s)':>9} | {'Comb.(g)':>8} | {'CO2(g)':>9}"
    )
    print("-" * largura)

    cenario_ant = None
    for r in resultados:
        if cenario_ant and cenario_ant != r["cenario"]:
            print("-" * largura)
        cenario_ant = r["cenario"]
        print(
            f"{r['cenario']:<18} | {r['controlador']:<22} | "
            f"{r['veiculos_iniciados']:>5} | {r['veiculos_concluidos']:>6} | {r['veiculos_inacabados']:>5} | "
            f"{r['espera_media_s']:>9.2f} | {r['viagem_media_s']:>9.2f} | {r['timeloss_medio_s']:>8.2f} | "
            f"{r['fila_media_veic']:>6.2f} | {r['emergencia_s']:>9.2f} | "
            f"{r['combustivel_medio_g']:>8.2f} | {r['co2_medio_g']:>9.2f}"
        )
    print("=" * largura)


def _imprimir_tabela_agregada(agregados: List[Dict[str, Any]]) -> None:
    largura = 166
    print("\n" + "=" * largura)
    print("MATRIZ COMPARATIVA 3x3 (MÉDIA ± DESVIO PADRÃO): AV. TANCREDO NEVES (ARACAJU-SE)")
    print("=" * largura)
    print(
        f"{'Cenário':<18} | {'Controlador':<22} | {'Seeds':>5} | {'Concl. (m±dp)':>14} | "
        f"{'Espera(s)':>14} | {'Viagem(s)':>14} | {'Fila(veíc)':>13} | "
        f"{'Emerg.(s)':>14} | {'Comb.(g)':>13} | {'CO2(g)':>15}"
    )
    print("-" * largura)

    cenario_ant = None
    for r in agregados:
        if cenario_ant and cenario_ant != r["cenario"]:
            print("-" * largura)
        cenario_ant = r["cenario"]
        print(
            f"{r['cenario']:<18} | {r['controlador']:<22} | {r['num_seeds']:>5} | "
            f"{r['veiculos_concluidos_media']:>6.1f}±{r['veiculos_concluidos_dp']:<6.1f} | "
            f"{r['espera_media_s_media']:>6.2f}±{r['espera_media_s_dp']:<6.2f} | "
            f"{r['viagem_media_s_media']:>6.2f}±{r['viagem_media_s_dp']:<6.2f} | "
            f"{r['fila_media_veic_media']:>6.2f}±{r['fila_media_veic_dp']:<5.2f} | "
            f"{r['emergencia_s_media']:>6.2f}±{r['emergencia_s_dp']:<6.2f} | "
            f"{r['combustivel_medio_g_media']:>6.1f}±{r['combustivel_medio_g_dp']:<5.1f} | "
            f"{r['co2_medio_g_media']:>7.1f}±{r['co2_medio_g_dp']:<6.1f}"
        )
    print("=" * largura)


def criar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Benchmark 3x3 SMOS SUMO com versionamento de hiperparâmetros")

    # Execução geral
    parser.add_argument("--cenarios", type=Path, required=True, help="Pasta contendo os .sumocfg")
    parser.add_argument("--semaforos-sumo", type=Path, default=None, help="Arquivo semaforos_adaptativos.add.xml")
    parser.add_argument("--saida", type=Path, default=Path("benchmark/resultados"), help="Pasta raiz de saída")
    parser.add_argument("--gui", action="store_true", help="Abre a interface gráfica sumo-gui")
    parser.add_argument("--delay", type=int, default=40, help="Delay visual em ms quando --gui estiver ativo")
    parser.add_argument("--duracao", type=float, default=3600.0, help="Tempo máximo simulado em segundos")
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        help="Número máximo de simulações independentes simultâneas (padrão 1)",
    )
    parser.add_argument("--apenas-cenario", type=str, default=None, help="Filtra um cenário (ex.: pequeno, medio, maximo)")
    parser.add_argument("--apenas-modo", type=str, default=None, help="Filtra um controlador (ex.: 3_Nossos_Agentes_SMOS)")

    # Sementes aleatórias
    parser.add_argument(
        "--seeds",
        type=str,
        default=None,
        help="Lista de seeds separadas por vírgula (ex.: 42,101,202). Sobrescreve --num-seeds.",
    )
    parser.add_argument(
        "--num-seeds",
        type=int,
        default=1,
        help="Quantidade de seeds da lista padrão (use 1 para tuning rápido ou 10 para validação estatística).",
    )

    # Identificação e versionamento de experimentos
    parser.add_argument("--config", type=Path, default=None, help="Arquivo JSON com hiperparâmetros dos agentes SMOS")
    parser.add_argument("--exp-nome", type=str, default="", help="Tag curta do experimento (ex.: ajuste_beta_1_5)")
    parser.add_argument("--observacao", type=str, default="", help="Nota livre registrada no histórico de experimentos")

    # Hiperparâmetros dos agentes SMOS (sobrescrevem defaults e --config)
    parser.add_argument("--alpha", type=float, default=None, help="Peso de g(n) - espera real acumulada")
    parser.add_argument("--beta", type=float, default=None, help="Peso de h(n) - espera projetada de Poisson")
    parser.add_argument("--gamma", type=float, default=None, help="Peso de p(n) - penalidade de queue spillback")
    parser.add_argument("--horizon-t", type=float, default=None, help="Horizonte de predição T (s) para Poisson")
    parser.add_argument("--spillback-threshold", type=float, default=None, help="Limiar de ocupação espacial [0..1]")
    parser.add_argument("--switch-margin", type=float, default=None, help="Margem de histerese para troca de fase (veíc·s)")
    parser.add_argument("--min-green", type=float, default=None, help="Tempo mínimo de verde (s)")
    parser.add_argument("--max-green", type=float, default=None, help="Tempo máximo de verde (s)")
    parser.add_argument("--yellow-time", type=float, default=None, help="Tempo fixo de amarelo (s)")
    parser.add_argument("--flow-bonus", type=float, default=None, help="Bônus de retenção de escoamento por veículo em movimento")
    parser.add_argument("--max-platoon", type=int, default=None, help="Máximo de veículos considerados no bônus de pelotão")
    parser.add_argument("--idle-h-damping", type=float, default=None, help="Fator de atenuação de h(n) em faixa sem veículos")
    parser.add_argument("--green-wave-dist", type=float, default=None, help="Distância máxima de pré-abertura em cascata (m)")
    parser.add_argument("--green-wave-max-tls", type=int, default=None, help="Máximo de semáforos pré-abertos em cascata")
    parser.add_argument(
        "--degradation-mode",
        type=str,
        choices=[DegradationMode.PROBABILISTIC.value, DegradationMode.FIXED_TIME.value],
        default=None,
        help="Política de degradação graciosa em caso de falha de sensor",
    )
    parser.add_argument("--fixed-arterial", type=float, default=None, help="Tempo fixo de contingência na arterial (s)")
    parser.add_argument("--fixed-cross", type=float, default=None, help="Tempo fixo de contingência na transversal (s)")

    return parser


def main() -> None:
    parser = criar_parser()
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs precisa ser pelo menos 1")
    if args.gui and args.jobs > 1:
        parser.error("--jobs maior que 1 não é compatível com --gui")

    smos_params = montar_smos_params(args)
    seeds = resolver_seeds(args)

    agora = datetime.now()
    data_hora_iso = agora.isoformat(timespec="seconds")
    tag_limpa = _sanitizar_tag(args.exp_nome)
    exp_id = f"exp_{agora.strftime('%Y%m%d_%H%M%S')}" + (f"_{tag_limpa}" if tag_limpa else "")

    pasta_saida_raiz: Path = args.saida
    pasta_rodada = pasta_saida_raiz / "experimentos" / exp_id
    pasta_xmls = pasta_rodada / "xmls"
    pasta_rodada.mkdir(parents=True, exist_ok=True)

    print(f"\n=== Iniciando rodada {exp_id} | seeds={seeds} | duração={args.duracao:.0f}s ===")
    print(f"Hiperparâmetros SMOS: alpha={smos_params.alpha}, beta={smos_params.beta}, gamma={smos_params.gamma}, "
          f"T={smos_params.prediction_horizon_T}s, spillback={smos_params.spillback_threshold}, "
          f"margin={smos_params.switch_margin}, flow_bonus={smos_params.active_flow_bonus_per_vehicle}\n")

    tarefas: List[Dict[str, Any]] = []
    for nome_cen, info in PERFIS_CENARIOS.items():
        if args.apenas_cenario and args.apenas_cenario.lower() not in nome_cen.lower():
            continue

        caminho_cfg = args.cenarios / info["arquivo"]
        if not caminho_cfg.exists():
            raise FileNotFoundError(f"Arquivo não encontrado: {caminho_cfg}")

        for ctrl in CONTROLADORES:
            if args.apenas_modo and args.apenas_modo.lower() not in ctrl.lower():
                continue

            for seed in seeds:
                tarefas.append(
                    {
                        "nome_cenario": nome_cen,
                        "caminho_cfg": caminho_cfg,
                        "lambda_art": info["lambda_art"],
                        "lambda_transv": info["lambda_transv"],
                        "nome_controlador": ctrl,
                        "pasta_xmls": pasta_xmls,
                        "arq_semaforos_sumo": args.semaforos_sumo,
                        "usar_gui": args.gui,
                        "delay_ms": args.delay,
                        "duracao_max": args.duracao,
                        "seed": seed,
                        "smos_params": smos_params,
                    }
                )

    resultados: List[Dict[str, Any]] = []
    num_workers = min(args.jobs, len(tarefas)) if tarefas else 1
    if num_workers <= 1:
        for tarefa in tarefas:
            resultados.append(rodar_simulacao(**tarefa))
    else:
        print(f"Executando {len(tarefas)} simulações com até {num_workers} processos em paralelo.")
        resultados_por_indice: List[Optional[Dict[str, Any]]] = [None] * len(tarefas)
        contexto = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=num_workers, mp_context=contexto) as executor:
            futuros = {
                executor.submit(rodar_simulacao, **{**tarefa, "mostrar_progresso": False}): indice
                for indice, tarefa in enumerate(tarefas)
            }
            pendentes = set(futuros)
            concluidas = 0
            while pendentes:
                finalizadas, pendentes = wait(
                    pendentes, timeout=10.0, return_when=FIRST_COMPLETED
                )
                if not finalizadas:
                    print(f"Simulações concluídas: {concluidas}/{len(tarefas)}; restantes em execução.")
                    continue
                for futuro in finalizadas:
                    indice = futuros[futuro]
                    resultados_por_indice[indice] = futuro.result()
                    concluidas += 1
                    tarefa = tarefas[indice]
                    print(
                        f"Concluídas {concluidas}/{len(tarefas)}: "
                        f"{tarefa['nome_cenario']} | {tarefa['nome_controlador']} | seed={tarefa['seed']}"
                    )
        resultados = [resultado for resultado in resultados_por_indice if resultado is not None]

    if resultados:
        salvar_e_imprimir(
            resultados_individuais=resultados,
            pasta_saida_raiz=pasta_saida_raiz,
            pasta_rodada=pasta_rodada,
            exp_id=exp_id,
            data_hora_iso=data_hora_iso,
            smos_params=smos_params,
            seeds=seeds,
            duracao_max=args.duracao,
            exp_nome=args.exp_nome,
            observacao=args.observacao,
        )
    else:
        print("[Aviso] Nenhuma combinação de cenário/controlador correspondeu aos filtros informados.")


if __name__ == "__main__":
    main()

# SMOS — Sistema Multiagentes Para Otimização Semafórica

Projeto prático da disciplina de **Inteligência Artificial** do Departamento de Computação (DComp) da **Universidade Federal de Sergipe (UFS)**.

O **SMOS** aplica **Sistemas Multiagentes Cooperativos** e **Busca Heurística A\* Adaptada** no simulador microscópico de tráfego **SUMO (Simulation of Urban MObility)** integrado ao Python via protocolo **TraCI**. O objetivo é reduzir congestionamentos, tempos de espera, filas, consumo de combustível, emissões de CO₂ e o tempo de resposta de ambulâncias e viaturas policiais ao longo da **Avenida Presidente Tancredo Neves**, em Aracaju-SE.

---

## 1. Visão Geral e Estrutura do Repositório

O ambiente modela um recorte real da malha viária de Aracaju extraído do OpenStreetMap (`mapa/mapa.net.xml`), com **45 interseções semaforizadas** (13 diretamente no eixo da Av. Tancredo Neves) e velocidades normalizadas conforme a hierarquia urbana local (60 km/h em arteriais/primárias, 50 km/h em secundárias/coletoras e 40 km/h em vias locais/residenciais).

O benchmark avalia o desempenho em uma **matriz experimental 3x3**:

- **3 cenários de demanda** (tráfego comum via distribuição de Poisson + ambulâncias e viaturas policiais de classe `emergency`, com 80% percorrendo o eixo bidirecional da Av. Tancredo Neves):
  - `1_Transito_Pequeno` (`cenario_pequeno.sumocfg`) — fluxo leve: 1.061 veículos comuns + **10 emergências** (5 ambulâncias e 5 viaturas policiais).
  - `2_Transito_Medio` (`cenario_medio.sumocfg`) — fluxo moderado: 2.659 veículos comuns + **15 emergências** (8 ambulâncias e 7 viaturas policiais).
  - `3_Transito_Maximo` (`cenario_maximo.sumocfg`) — horário de pico: 5.783 veículos comuns + **20 emergências** (10 ambulâncias e 10 viaturas policiais).
- **3 controladores semafóricos** detalhados na seção seguinte.

### Estrutura de Pastas

```text
smos-sumo/
├── agentes/
│   ├── __init__.py
│   └── smos_agentes.py                # TrafficLightAgent (Agente 1) e CentralAgent (Agente 2)
├── benchmark/
│   ├── __init__.py
│   ├── benchmark.py                   # Executor 3x3, multi-seed, emissões e versionamento
│   └── resultados/                    # Saídas das rodadas, CSVs e histórico de experimentos
│       ├── historico_experimentos.csv
│       ├── comparativo_final_3x3.csv
│       └── experimentos/<exp_id>/
│           ├── parametros_utilizados.json
│           ├── comparativo_final_3x3.csv
│           ├── resultados_detalhados_seeds.csv
│           └── xmls/
├── cenarios/
│   ├── cenarios.py                    # Gerador reprodutível de rotas comuns, emergências e .sumocfg
│   ├── cenario_pequeno.sumocfg
│   ├── cenario_medio.sumocfg
│   ├── cenario_maximo.sumocfg
│   └── rotas_*_{comum,emerg}.rou.xml
├── mapa/
│   ├── mapa.net.xml                   # Rede viária de Aracaju com velocidades normalizadas
│   ├── semaforos_adaptativos.add.xml  # Programa nativo 'adaptativo_smtt' (45/45 semáforos)
│   ├── gerar_semaforos_adaptativos.py # Script reprodutível do XML adaptativo
│   ├── normalizar_velocidades.py      # Script reprodutível de normalização de velocidades
│   ├── bairros.add.xml                # Polígonos visuais dos bairros (SUMO-GUI)
│   └── bairros.taz.xml                # Zonas de origem e destino (TAZ)
├── RELATORIO/                         # Fundamentação teórica em PDF e referências
├── RELATORIO_IMPLEMENTACAO.md         # Auditoria técnica e log de correções
└── README.md
```

---

## 2. Os 3 Modelos de Controle Comparados

### 2.1. `1_Tempo_Fixo` — Semáforos de Tempo Fixo (Baseline)

Controlador estático padrão gravado na rede base (`mapa/mapa.net.xml`). Os ciclos de verde, amarelo e vermelho são rígidos e não reagem a filas, variações de fluxo ou aproximação de veículos de emergência. Serve como linha de base (*baseline*) do comparativo.

### 2.2. `2_Inteligente_SUMO` — Controle Adaptativo Nativo do SUMO (`adaptativo_smtt`)

Utiliza o controlador atuado nativo do SUMO (`type="actuated"`), carregado de `mapa/semaforos_adaptativos.add.xml` com `programID="adaptativo_smtt"` e cobertura de **100% da rede (45/45 semáforos)**.

- Estende dinamicamente as fases verdes veiculares principais entre `minDur = 10 s` e `maxDur = 60 s` enquanto detectar intervalos entre veículos menores que `max-gap = 3,0 s` (com `jam-threshold = 15,0 s`), mantendo fases amarelas fixas em `3,0 s`.
- É anexado automaticamente pelo `benchmark/benchmark.py` via `-a` (preservando os polígonos e zonas TAZ do `.sumocfg`) e ativado via `traci.trafficlight.setProgram(tl_id, "adaptativo_smtt")`.

### 2.3. `3_Nossos_Agentes_SMOS` — Arquitetura Multiagentes em Duas Camadas

Implementado em `agentes/smos_agentes.py`, divide a inteligência em duas camadas cooperativas sobre TraCI:

#### Agente 1 — `TrafficLightAgent` (Semáforo Local / Sensor e Atuador)

- **Percepção (Vetor Fatorado — `FactoredState`):** coleta em lote por faixa veicular tempo acumulado de espera, contagem total de veículos, fila parada, veículos em escoamento ativo, velocidade média e detecção local de emergências.
- **Atuação exclusiva e segurança:** trava o temporizador interno do SUMO via `setPhaseDuration` para que apenas o agente execute trocas de fase, respeitando estritamente:
  - Verde mínimo: **10 s**;
  - Verde máximo: **60 s**;
  - Amarelo fixo: **3 s**.

#### Agente 2 — `CentralAgent` (Central Coordenadora / Heurística A\* Adaptada)

A cada passo de simulação, avalia a criticidade de cada fase verde candidata pela função heurística adaptada:

```text
f(n) = alpha * g(n) + beta * h(n) - gamma * p(n) + B_fluxo(n)
```

Componentes da avaliação:

- **g(n) — Custo Real (veic·s):** soma dos tempos de espera acumulados dos veículos retidos nas faixas da fase.
- **h(n) — Sensor Virtual de Poisson (veic·s):** estima chegadas futuras no horizonte `T` por `N_est = lambda * T` e converte para espera projetada equivalente `h(n) = (lambda * T) * (T / 2)`, mantendo a mesma unidade de `g(n)`. Em vias vazias, é atenuado por `idle_h_damping` para evitar verdes fantasmas.
- **p(n) — Penalidade de Queue Spillback:** calcula a ocupação espacial `(N_veic * L_medio) / L_destino` na faixa de destino principal (priorizando direção reta `'s'`). Acima de `spillback_threshold` (padrão 80%), aplica penalidade quadrática para impedir o envio de carros para quarteirões já saturados.
- **B_fluxo(n) — Proteção ao Escoamento de Pelotão:** como `getWaitingTime()` zera assim que os carros aceleram (`v > 0,1 m/s`), este bônus protege pelotões em movimento na fase verde atual (até `max_platoon_vehicles`). Zera imediatamente quando a via esvazia (preservando a eliminação de verde ocioso) ou quando há risco de *spillback*.
- **Green Wave em Cascata para Emergências:** consulta `traci.vehicle.getNextTLS()` para pré-abrir de forma coordenada até `emergency_green_wave_max_intersections` cruzamentos à frente dentro de `emergency_green_wave_distance` metros, retornando à heurística normal assim que a ambulância ou viatura passa.
- **Degradação Graciosa em Dois Níveis:** quando um sensor falha (`sensor_online = False`), opera em modo `probabilistic` (alocando verde proporcionalmente a `beta * h(n)` via Poisson) ou em modo `fixed_time` (plano determinístico de contingência para inobservabilidade total).

---

## 3. Guia de Parâmetros e Pesos Heurísticos (Tuning)

Todos os hiperparâmetros podem ser ajustados via CLI ou arquivo JSON (`--config`) e ficam registrados automaticamente a cada execução.

### 3.1. Pesos da Heurística `f(n)`

| Parâmetro (JSON) | Flag CLI | Padrão | O que controla | Ao aumentar | Ao diminuir |
| :--- | :--- | :---: | :--- | :--- | :--- |
| `alpha` | `--alpha` | `1.0` | Peso de `g(n)` (espera real acumulada) | Mais reativo a filas já paradas | Dá menos peso à fila instantânea |
| `beta` | `--beta` | `1.2` | Peso de `h(n)` (previsão de Poisson) | Prioriza mais o eixo arterial e antecipação | Comportamento mais reativo ao estado atual |
| `gamma` | `--gamma` | `15.0` | Peso de `p(n)` (risco de *spillback*) | Bloqueia mais cedo envio para vias cheias | Tolera maior saturação no quarteirão seguinte |
| `prediction_horizon_T` | `--horizon-t` | `15.0` | Janela futura `T` (s) de Poisson | Amplia peso de `h(n)` (escala com `T² / 2`) | Reduz alcance da previsão futura |
| `spillback_threshold` | `--spillback-threshold` | `0.80` | Limiar de ocupação espacial (`0..1`) | Só penaliza destino quase lotado | Ativa proteção de *spillback* mais cedo |

### 3.2. Segurança, Escoamento e Histerese

| Parâmetro (JSON) | Flag CLI | Padrão | O que controla | Ao aumentar | Ao diminuir |
| :--- | :--- | :---: | :--- | :--- | :--- |
| `min_green_time` | `--min-green` | `10.0` | Verde mínimo obrigatório (s) | Menos trocas; mais risco de verde ocioso | Trocas mais rápidas (abaixo de 10 s viola regra) |
| `max_green_time` | `--max-green` | `60.0` | Verde máximo obrigatório (s) | Escoa filas maiores; aumenta espera transversal | Ciclos mais curtos e maior alternância |
| `yellow_time` | `--yellow-time` | `3.0` | Amarelo fixo obrigatório (s) | Mais tempo perdido em transições | Menos perda (abaixo de 3 s viola segurança) |
| `switch_margin` | `--switch-margin` | `10.0` | Histerese mínima (veic·s) para troca | Reduz oscilações entre fases | Troca de fase com maior sensibilidade |
| `active_flow_bonus_per_vehicle` | `--flow-bonus` | `8.0` | Bônus por veículo em movimento no verde | Protege mais o escoamento de pelotões | Encerra o verde mais cedo para transversais |
| `max_platoon_vehicles` | `--max-platoon` | `12` | Teto de veículos no bônus de pelotão | Estende mais combos longos na arterial | Limita extensão em horários de pico |
| `idle_h_damping` | `--idle-h-damping` | `0.1` | Atenuação de `h(n)` em faixa vazia | Maior chance de abrir via sem carros | Reforça eliminação de verde ocioso |

### 3.3. Emergência e Degradação Graciosa

| Parâmetro (JSON) | Flag CLI | Padrão | O que controla | Ao aumentar | Ao diminuir |
| :--- | :--- | :---: | :--- | :--- | :--- |
| `emergency_green_wave_distance` | `--green-wave-dist` | `350.0` | Distância de pré-abertura em cascata (m) | Limpa corredor mais cedo; retém transversais | Atuação mais próxima do cruzamento |
| `emergency_green_wave_max_intersections` | `--green-wave-max-tls` | `3` | Máx. de semáforos pré-abertos à frente | Corredor verde mais longo na avenida | Menor impacto colateral na malha |
| `degradation_mode` | `--degradation-mode` | `probabilistic` | Política em falha de sensor | `probabilistic`: rateio via `beta * h(n)` | `fixed_time`: tempos fixos de contingência |
| `fixed_time_arterial` | `--fixed-arterial` | `45.0` | Verde arterial em contingência (s) | Mais tempo para a via principal | Equilibra mais com vias transversais |
| `fixed_time_cross` | `--fixed-cross` | `25.0` | Verde transversal em contingência (s) | Mais tempo para vias transversais | Prioriza mais a via principal |

### Registro e Versionamento Automático de Experimentos

Cada rodada do `benchmark/benchmark.py` gera automaticamente um histórico completo sem sobrescrever testes anteriores:

1. **Identificador único (`exp_id`):** formato `exp_AAAAMMDD_HHMMSS` ou `exp_AAAAMMDD_HHMMSS_<exp-nome>`.
2. **Pasta isolada (`<saida>/experimentos/<exp_id>/`):**
   - `parametros_utilizados.json` — registro completo dos hiperparâmetros, seeds, duração e observações (pode ser reutilizado depois com `--config`).
   - `resultados_detalhados_seeds.csv` — métricas individuais de cada `(cenario, controlador, seed)`.
   - `comparativo_final_3x3.csv` — resumo da matriz (direto para 1 seed ou **média e desvio padrão** para `N > 1` seeds).
   - `xmls/` — arquivos `tripinfo_*.xml` e `summary_*.xml` da rodada.
3. **Histórico mestre (`<saida>/historico_experimentos.csv`):** atualizado por *append* a cada execução, consolidando `exp_id`, timestamp, tag/observação, todos os pesos usados, resumo das métricas do SMOS e o caminho do CSV detalhado.

---

## 4. Como Executar

### 4.1. Pré-requisitos

- **Python 3.10+**
- **Eclipse SUMO** (testado com SUMO 1.18.0) com `sumo` e `sumo-gui` no `PATH`
- Variável `SUMO_HOME` definida e pacote `traci` instalado

No Ubuntu/Debian:

```bash
sudo apt update && sudo apt install -y sumo sumo-tools sumo-doc python3-traci
export SUMO_HOME=/usr/share/sumo
```

Execute todos os comandos a partir da **raiz do repositório** (`smos-sumo/`).

### 4.2. Matriz Completa 3x3 (Rápido — 1 Seed para Debug/Tuning)

```bash
python3 -m benchmark.benchmark \
  --cenarios cenarios \
  --semaforos-sumo mapa/semaforos_adaptativos.add.xml \
  --saida benchmark/resultados \
  --num-seeds 1 \
  --exp-nome baseline_tuning
```

### 4.3. Validação Estatística Completa (10 Seeds — Média e Desvio Padrão)

```bash
python3 -m benchmark.benchmark \
  --cenarios cenarios \
  --semaforos-sumo mapa/semaforos_adaptativos.add.xml \
  --saida benchmark/resultados \
  --num-seeds 10 \
  --exp-nome validacao_10seeds \
  --observacao "Rodada oficial com 10 sementes padrao"
```

Para informar sementes personalizadas, use `--seeds 42,101,202,303,404`.

### 4.4. Calibração de Pesos via CLI ou Arquivo JSON

**Passando pesos diretamente pela CLI:**

```bash
python3 -m benchmark.benchmark \
  --cenarios cenarios \
  --semaforos-sumo mapa/semaforos_adaptativos.add.xml \
  --saida benchmark/resultados \
  --num-seeds 1 \
  --alpha 1.0 \
  --beta 1.5 \
  --gamma 20.0 \
  --horizon-t 15 \
  --spillback-threshold 0.75 \
  --switch-margin 12.0 \
  --flow-bonus 10.0 \
  --exp-nome teste_beta15_gamma20 \
  --observacao "Teste aumentando peso de Poisson e spillback"
```

**Reproduzindo ou derivando de um `parametros_utilizados.json` salvo anteriormente:**

```bash
python3 -m benchmark.benchmark \
  --cenarios cenarios \
  --semaforos-sumo mapa/semaforos_adaptativos.add.xml \
  --saida benchmark/resultados \
  --config benchmark/resultados/experimentos/<exp_id>/parametros_utilizados.json \
  --beta 1.8 \
  --exp-nome derivacao_beta18
```

Qualquer flag passada na CLI sobrescreve apenas o parâmetro correspondente do arquivo JSON.

### 4.5. Execução Visual no `sumo-gui`

```bash
python3 -m benchmark.benchmark \
  --cenarios cenarios \
  --semaforos-sumo mapa/semaforos_adaptativos.add.xml \
  --saida benchmark/resultados \
  --gui \
  --delay 40 \
  --apenas-cenario medio \
  --apenas-modo 3_Nossos_Agentes_SMOS \
  --exp-nome inspecao_visual_medio
```

Filtros úteis:

- `--apenas-cenario`: `pequeno`, `medio` ou `maximo`.
- `--apenas-modo`: `1_Tempo_Fixo`, `2_Inteligente_SUMO` ou `3_Nossos_Agentes_SMOS`.
- `--duracao`: limita o tempo simulado em segundos (ex.: `--duracao 600` para testes rápidos).

### 4.6. Scripts de Manutenção do Mapa e Cenários (Opcional)

```bash
# Regenerar mapa/semaforos_adaptativos.add.xml (45/45 semáforos, zero warnings)
python3 mapa/gerar_semaforos_adaptativos.py

# Normalizar velocidades da rede viária conforme hierarquia urbana
python3 mapa/normalizar_velocidades.py

# Regerar apenas as rotas estruturadas de emergência (preservando tráfego comum)
python3 -m cenarios.cenarios --rede mapa/mapa.net.xml --taz mapa/bairros.taz.xml --saida cenarios --apenas-emergencias
```

---

## 5. Explicação das Métricas Geradas

As simulações executam com `--tripinfo-output.write-unfinished true` e `--device.emissions.probability 1.0`. Quando `num_seeds > 1`, cada métrica numérica ganha as colunas `*_media` e `*_dp` (desvio padrão amostral).

| Métrica | Unidade | Descrição |
| :--- | :---: | :--- |
| `veiculos_iniciados` | veíc | Total de veículos que entraram na rede durante a simulação. |
| `veiculos_concluidos` | veíc | **Throughput:** veículos que completaram a rota antes do fim (`arrival >= 0`). |
| `veiculos_inacabados` | veíc | Veículos que ainda estavam circulando ou retidos ao término do horizonte. |
| `taxa_conclusao_pct` | % | Percentual de conclusão (`100 * concluidos / iniciados`). |
| `espera_media_s` | s | Tempo médio parado (`waitingTime`, velocidade menor que `0,1 m/s`) sobre todos os veículos iniciados. |
| `viagem_media_s` | s | Duração média de viagem (`duration`) calculada **apenas sobre veículos concluídos**, evitando distorção por viagens truncadas. |
| `timeloss_medio_s` | s | Atraso total médio (`timeLoss`) em relação ao percurso ideal em velocidade livre. |
| `fila_media_veic` | veíc | Soma média de veículos parados nas faixas veiculares monitoradas, amostrada a cada 15 s. |
| `emergencia_s` | s | Tempo médio de travessia de ambulâncias e viaturas policiais (filtro unificado `eh_veiculo_emergencia`). |
| `combustivel_medio_g` | g | Consumo médio de combustível por veículo extraído de `emissions/@fuel_abs` (convertido de mg para g). |
| `co2_medio_g` | g | Emissão média de CO₂ por veículo extraída de `emissions/@CO2_abs` (convertida de mg para g). |

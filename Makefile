.DEFAULT_GOAL := help
.PHONY: help setup sim

C ?=
M ?= all
T ?= 3600
S ?= 1
PYTHON ?= python3
J ?= 1
GUI ?= 0
DELAY ?= 40
W ?=
H ?=
G ?=
F ?=
E ?=
D ?=

ifeq ($(filter $(C),all min mid max),$(if $(strip $(C)),$(C),))
else
$(error C deve ser all, min, mid ou max)
endif
ifeq ($(filter $(M),all m1 m2 m3),)
$(error M deve ser all, m1, m2 ou m3)
endif

ifneq ($(strip $(W)),)
ifneq ($(words $(W)),3)
$(error W recebe 3 posições: alpha beta gamma; use - para manter um padrão)
endif
endif
ifneq ($(strip $(H)),)
ifneq ($(words $(H)),3)
$(error H recebe 3 posições: horizonte spillback switch-margin; use - para manter um padrão)
endif
endif
ifneq ($(strip $(G)),)
ifneq ($(words $(G)),3)
$(error G recebe 3 posições: verde-min verde-max amarelo; use - para manter um padrão)
endif
endif
ifneq ($(strip $(F)),)
ifneq ($(words $(F)),3)
$(error F recebe 3 posições: flow-bonus max-platoon idle-damping; use - para manter um padrão)
endif
endif
ifneq ($(strip $(E)),)
ifneq ($(words $(E)),2)
$(error E recebe 2 posições: distância green-wave e máximo de semáforos; use - para manter um padrão)
endif
endif
ifneq ($(strip $(D)),)
ifneq ($(words $(D)),3)
$(error D recebe 3 posições: modo contingência verde-arterial verde-transversal; use - para manter um padrão)
endif
endif

Q ?=

ifneq ($(strip $(Q)),)
ifneq ($(words $(Q)),2)
$(error Q recebe 2 posições: queue-threshold queue-weight; use - para manter um padrão)
endif
endif

CENARIO_NOME_min = pequeno
CENARIO_NOME_mid = medio
CENARIO_NOME_max = maximo
CENARIO_OPT = $(if $(filter all,$(C)),,--apenas-cenario $(CENARIO_NOME_$(C)))
MODO_NOME_m1 = 1_Tempo_Fixo
MODO_NOME_m2 = 2_Inteligente_SUMO
MODO_NOME_m3 = 3_Nossos_Agentes_SMOS
MODO_OPT = $(if $(filter all,$(M)),,--apenas-modo $(MODO_NOME_$(M)))
GUI_OPT = $(if $(filter 1,$(GUI)),--gui --delay $(DELAY),)

arg = $(if $(filter-out -,$(strip $(2))),--$(1) $(2))
SMOS_OPT = $(call arg,alpha,$(word 1,$(W))) $(call arg,beta,$(word 2,$(W))) \
	$(call arg,gamma,$(word 3,$(W))) $(call arg,horizon-t,$(word 1,$(H))) \
	$(call arg,spillback-threshold,$(word 2,$(H))) $(call arg,switch-margin,$(word 3,$(H))) \
	$(call arg,min-green,$(word 1,$(G))) $(call arg,max-green,$(word 2,$(G))) \
	$(call arg,yellow-time,$(word 3,$(G))) $(call arg,flow-bonus,$(word 1,$(F))) \
	$(call arg,max-platoon,$(word 2,$(F))) $(call arg,idle-h-damping,$(word 3,$(F))) \
	$(call arg,green-wave-dist,$(word 1,$(E))) $(call arg,green-wave-max-tls,$(word 2,$(E))) \
	$(call arg,queue-threshold,$(word 1,$(Q))) $(call arg,queue-weight,$(word 2,$(Q))) \
	$(call arg,degradation-mode,$(word 1,$(D))) $(call arg,fixed-arterial,$(word 2,$(D))) \
	$(call arg,fixed-cross,$(word 3,$(D)))

help:
	@printf '\033[1;36mCOMANDOS\033[0m\n'
	@printf '  make sim C=all M=all              roda tudo com os padrões\n'
	@printf '  make sim C=max M=m3 T=3600        máximo, agentes SMOS, 3600 s simulados\n'
	@printf '  make setup                        instala as dependências\n'
	@printf '\033[1;36mFILTROS\033[0m\n'
	@printf '  C: cenário: all=todos, min=pequeno, mid=médio, max=máximo (padrão all)\n'
	@printf '  M: controlador: all=todos, m1=fixo, m2=adaptativo SUMO, m3=nossos agentes\n'
	@printf '  T: duração máxima em segundos simulados (padrão 3600); S: número de seeds (padrão 1); J: processos simultâneos (padrão 1)\n'
	@printf '\033[1;36mAJUSTES DOS AGENTES\033[0m — grupos opcionais; valores separados por espaço e na ordem mostrada.\n'
	@printf '  W="alpha beta gamma": fila atual, previsão de chegadas, penalidade por destino cheio. Padrão: "1.0 1.2 15".\n'
	@printf '      Ex.: W="1.0 1.6 50"; para mudar só beta: W="- 1.6 -".\n'
	@printf '  H="horizonte limiar margem": previsão em segundos, ocupação para spillback (0..1), margem para trocar fase. Padrão: "15 0.8 10".\n'
	@printf '  G="verde-mín verde-máx amarelo": duração das fases em segundos. Padrão: "10 60 3".\n'
	@printf '  F="bônus fluxo máx-pelotão atenuação": protege carros em movimento, limita o grupo, reduz previsão em via vazia. Padrão: "8 12 0.1".\n'
	@printf '  E="distância máx-semáforos": alcance e tamanho da onda verde de emergência. Padrão: "350 3".\n'
	@printf '  D="modo verde-arterial verde-transversal": contingência de sensor; modo é probabilistic ou fixed_time, tempos em segundos. Padrão: "probabilistic 45 25".\n'
	@printf '  Use - numa posição para preservar o padrão. Ex.: make sim C=max M=m3 G="- 50 -".\n'
	@printf '  Ajustes detalhados: make sim C=max M=m3 W="1.0 1.6 50" H="15 0.8 10" G="10 60 3" F="8 12 0.1" E="350 3" D="probabilistic 45 25".\n'
	@printf '  PYTHON=python3 escolhe o interpretador; make setup instala requirements.txt nele.\n'

setup:
	$(PYTHON) -m pip install -r requirements.txt

sim:
	$(PYTHON) -m benchmark.benchmark --cenarios cenarios --semaforos-sumo mapa/semaforos_adaptativos.add.xml --saida benchmark/resultados --num-seeds $(S) --duracao $(T) --jobs $(J) $(CENARIO_OPT) $(MODO_OPT) $(GUI_OPT) $(SMOS_OPT)

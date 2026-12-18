#!/usr/bin/env python3
"""
extrator_ofertas.py: transforma a planilha de ofertas ("Planejado-AAAA-N - Visualização") no JSON de
ofertas que o motor (motor_grade.py) e o app (app.py) leem.

Uso:
    python extrator_ofertas.py "Planejado-2027-1 - Visualização.xlsx" --curriculo curriculo_85783_2022-2.json
    python extrator_ofertas.py "Planejado-2027-1 - Visualização - Turmas.csv"

Aceita .xlsx (aba "Turmas") ou .csv (a aba "Turmas" exportada). Opções:
    --curriculo  currículo em JSON. Serve para normalizar códigos antigos (ICP101 -> ICP359) e conferir as horas.
                 Se omitido, procura curriculo_*.json na pasta atual e em grades_curricular/.
    --periodo    ex.: 2027-1. Se omitido, é lido do nome do arquivo.
    --curso      sigla do curso que filtra as turmas (padrão BCC): fica quem tem vaga para ele.
    --todas      não filtra por curso: exporta todas as turmas da planilha.
    --aba        nome da aba do .xlsx (padrão Turmas).
    --saida      arquivo de saída (padrão ofertas_<período>.json na pasta atual).

Como a planilha é organizada (aba Turmas):
  * Cada turma é um BLOCO de linhas. O bloco começa na linha em que Docente E Disciplina estão preenchidos.
  * Uma linha com Disciplina preenchida e SEM Docente é a mesma turma listada sob outro código (código antigo
    ou disciplina da pós-graduação). Os encontros e as vagas ficam espalhados entre essas linhas.
  * Uma linha com Docente preenchido e SEM Disciplina é outro docente da mesma turma (turma com dois docentes).
  * Há duas listas independentes lado a lado: TURMA (cursos com vaga, "Abrir?", número no SIGA, restrição)
    e AULAS (dia, horário, tipo, sala, tipo da sala, lotação).

Só usa a biblioteca padrão; para ler .xlsx precisa do openpyxl (pip install openpyxl).
"""
import argparse
import csv
import json
import re
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

# ----------------------------------------------------------------------------------------------
# Layout esperado da aba Turmas (índice de cada coluna, contando a partir de 0)
# ----------------------------------------------------------------------------------------------
COLUNA = {
    "docente": 0, "disciplina": 1, "periodo": 2, "horas": 3, "vagas": 4, "vagas_siga": 5, "nivel": 6, "tipo": 7,
    "curso": 8, "abrir": 9, "numero_siga": 10, "restricao": 11,
    "dia": 12, "horario": 13, "tipo_da_aula": 14, "sala": 15, "tipo_da_sala": 16, "lotacao": 17,
}
TOTAL_DE_COLUNAS = 18

# (linha do cabeçalho: 0 = linha dos grupos, 1 = linha dos nomes das colunas) -> {coluna: início do texto esperado}
# Só o começo do texto é comparado, porque alguns títulos trazem contagens que mudam ("Já pode abrir? S:94 N:1").
CABECALHO_ESPERADO = {
    0: {0: "docente", 1: "disciplina", 2: "período", 3: "horas", 4: "vagas", 5: "vagas siga", 6: "nível", 7: "tipo",
        8: "turma", 12: "aulas", 15: "salas"},
    1: {8: "código / nome", 9: "já pode abrir", 10: "número", 11: "restrição", 12: "dia", 13: "horário",
        14: "tipo", 15: "sala", 16: "tipo", 17: "lotação"},
}

DIAS_DA_SEMANA = {"SEG": 0, "TER": 1, "QUA": 2, "QUI": 3, "SEX": 4, "SAB": 5, "DOM": 6}
SITUACAO_PELO_ABRIR = {"SIM": "confirmada", "N/A": "externa", "": "pendente", "NAO": "cancelada"}
CATEGORIA_PELO_TIPO_DE_OFERTA = {"elet": "eletiva", "svc": "servico", "out": "outra",
                                 "ppgi": "pos_graduacao", "profcomp": "pos_graduacao"}
PADRAO_DE_PERIODO = re.compile(r"^(\d+)\s*T\s*(\d+)$", re.IGNORECASE)          # "5 T1" = 5º período, turma 1
PADRAO_DE_DISCIPLINA = re.compile(r"^\s*([A-Za-z0-9]+)\s*-\s*(.+?)\s*$")        # "ICP131 - Programação de Computadores I"
PADRAO_DE_HORARIO = re.compile(r"^(\d{1,2})(?:[h:](\d{2}))?\s*-\s*(\d{1,2})(?:[h:](\d{2}))?\s*h?$", re.IGNORECASE)

CAMPOS_DA_TURMA = ["codigo", "nome", "codigos_cruzados", "docentes", "tipo_de_oferta", "categoria", "periodo_recomendado",
                   "numero_da_turma", "horas_semanais", "numeros_siga", "abrir", "situacao", "restrita_aos_cursos",
                   "vagas_por_curso", "aulas", "horario_completo", "linha_na_planilha"]

LEGENDA = {
    "situacao": "confirmada = 'Abrir?' é SIM; externa = N/A (turma de outra unidade); pendente = sem informação; cancelada = NÃO",
    "horario_completo": "false quando falta horário ou há horário ilegível; o motor deve tratar com cuidado ou descartar",
    "aulas": "inicio_min e fim_min em minutos desde a meia-noite; dois encontros colidem se estão no mesmo dia e inicio_a < fim_b e inicio_b < fim_a",
    "codigos_cruzados": "outros códigos sob os quais a mesma turma é listada (código antigo, pós-graduação); os encontros da turma podem estar em qualquer uma das linhas",
    "listada_em": "código da linha da planilha em que o encontro ou a vaga aparece",
    "horas_semanais": "coluna 'Horas' da planilha: horas de aula por semana (ex.: 4 para 60 h no semestre)",
}


class ErroDeLayout(Exception):
    """A planilha não tem o formato esperado; a mensagem diz o que está diferente."""


# ----------------------------------------------------------------------------------------------
# Leitura do arquivo (csv ou xlsx) como uma lista de linhas de texto
# ----------------------------------------------------------------------------------------------
def texto_da_celula(valor):
    """Qualquer valor de célula vira texto limpo ('' para vazio; 4.0 vira '4')."""
    if valor is None:
        return ""
    if isinstance(valor, float) and valor.is_integer():
        return str(int(valor))
    return str(valor).strip()


def ler_linhas_do_csv(caminho):
    for codificacao in ("utf-8-sig", "cp1252"):
        try:
            with open(caminho, newline="", encoding=codificacao) as arquivo:
                return [[texto_da_celula(c) for c in linha] for linha in csv.reader(arquivo)]
        except UnicodeDecodeError:
            continue
    raise ErroDeLayout(f"Não consegui ler {caminho} (codificação desconhecida).")


def ler_linhas_do_xlsx(caminho, aba):
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise SystemExit("Para ler .xlsx instale o openpyxl:  pip install openpyxl\n"
                         "(ou exporte a aba Turmas como .csv e use o .csv)")
    planilha = load_workbook(caminho, data_only=True, read_only=True)
    if aba not in planilha.sheetnames:
        raise ErroDeLayout(f'A planilha não tem a aba "{aba}". Abas encontradas: {", ".join(planilha.sheetnames)}. '
                           "Use --aba para escolher a aba certa.")
    return [[texto_da_celula(c) for c in linha] for linha in planilha[aba].iter_rows(values_only=True)]


def ler_linhas(caminho, aba):
    extensao = Path(caminho).suffix.lower()
    if extensao == ".csv":
        return ler_linhas_do_csv(caminho)
    if extensao in (".xlsx", ".xlsm"):
        return ler_linhas_do_xlsx(caminho, aba)
    raise ErroDeLayout(f"Formato não suportado: {extensao}. Use .xlsx ou .csv.")


def validar_layout(linhas):
    """
    Confere o cabeçalho (duas linhas) e devolve o índice da primeira linha de dados.
    Para com uma mensagem clara se a planilha mudou de formato, em vez de gerar um JSON errado.
    """
    topo = next((i for i, linha in enumerate(linhas[:15]) if linha and linha[0].strip().casefold() == "docente"), None)
    if topo is None or topo + 1 >= len(linhas):
        raise ErroDeLayout('Não encontrei o cabeçalho da aba Turmas (uma linha que começa com "Docente").')
    problemas = []
    for deslocamento, esperados in CABECALHO_ESPERADO.items():
        linha = linhas[topo + deslocamento] + [""] * TOTAL_DE_COLUNAS
        for coluna, esperado in esperados.items():
            encontrado = linha[coluna].strip().casefold()
            if not encontrado.startswith(esperado):
                problemas.append(f'linha {topo + deslocamento + 1}, coluna {coluna + 1}: esperava "{esperado}", '
                                 f'encontrei "{linha[coluna]}"')
    if problemas:
        raise ErroDeLayout("O layout da planilha mudou; ajuste COLUNA/CABECALHO_ESPERADO no script.\n  " + "\n  ".join(problemas))
    return topo + 2


# ----------------------------------------------------------------------------------------------
# Interpretação das células
# ----------------------------------------------------------------------------------------------
def sem_acentos(texto):
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")


def numero_ou_none(texto):
    """'60' -> 60, '2.5' -> 2.5, '' ou '?' ou '#N/A' -> None."""
    try:
        valor = float(texto.replace(",", "."))
    except ValueError:
        return None
    return int(valor) if valor.is_integer() else valor


def texto_ou_none(texto):
    """Vazio, '?' ou '? T' (valor desconhecido na planilha) viram None."""
    return None if (not texto or texto.startswith("?") or texto.startswith("#")) else texto


def converter_horario(texto):
    """'08-10h' -> (480, 600); '18h30-20h10' -> (1110, 1210); ilegível ('? h') -> None."""
    encontrado = PADRAO_DE_HORARIO.match(texto.strip())
    if not encontrado:
        return None
    hora_i, min_i, hora_f, min_f = encontrado.groups()
    inicio, fim = int(hora_i) * 60 + int(min_i or 0), int(hora_f) * 60 + int(min_f or 0)
    return (inicio, fim) if 0 <= inicio < fim <= 24 * 60 else None


def formatar_minutos(minutos):
    return f"{minutos // 60:02d}:{minutos % 60:02d}"


def separar_codigo_e_nome(texto):
    """'ICP131 - Programação de Computadores I' -> ('ICP131', 'Programação de Computadores I')."""
    encontrado = PADRAO_DE_DISCIPLINA.match(texto)
    return (encontrado.group(1), encontrado.group(2)) if encontrado else (None, None)


def separar_docentes(texto):
    """Lista de docentes; 'Sem Docente' (turma sem docente definido) vira lista vazia."""
    if not texto or sem_acentos(texto).casefold() == "sem docente":
        return []
    return [nome.strip() for nome in re.split(r"\s*;\s*|\s+/\s+", texto) if nome.strip()]


def interpretar_tipo_de_oferta(texto):
    """'5 T1' -> ('periodo', 5, 1); 'Elet' -> ('eletiva', None, None); desconhecido -> ('outra', None, None)."""
    encontrado = PADRAO_DE_PERIODO.match(texto.strip())
    if encontrado:
        return "periodo", int(encontrado.group(1)), int(encontrado.group(2))
    return CATEGORIA_PELO_TIPO_DE_OFERTA.get(sem_acentos(texto).strip().casefold(), "outra"), None, None


def interpretar_aula(linha, listada_em):
    """Devolve (aula, None) se a linha tem um encontro legível, (None, texto) se for ilegível, (None, None) se não há encontro."""
    dia_texto, horario_texto = linha[COLUNA["dia"]], linha[COLUNA["horario"]]
    if not dia_texto and not horario_texto:
        return None, None
    dia = sem_acentos(dia_texto).upper()
    horario = converter_horario(horario_texto)
    if dia not in DIAS_DA_SEMANA or horario is None:
        return None, f'{dia_texto or "?"} {horario_texto or "?"}'.strip()
    inicio, fim = horario
    lotacao = numero_ou_none(linha[COLUNA["lotacao"]])
    return {
        "dia": dia_texto.upper(), "dia_numero": DIAS_DA_SEMANA[dia], "inicio_min": inicio, "fim_min": fim,
        "inicio": formatar_minutos(inicio), "fim": formatar_minutos(fim),
        "tipo": texto_ou_none(linha[COLUNA["tipo_da_aula"]]), "sala": texto_ou_none(linha[COLUNA["sala"]]),
        "tipo_sala": texto_ou_none(linha[COLUNA["tipo_da_sala"]]),
        "lotacao": int(lotacao) if lotacao is not None else None, "listada_em": listada_em,
    }, None


# ----------------------------------------------------------------------------------------------
# Agrupamento das linhas em blocos (um bloco = uma turma)
# ----------------------------------------------------------------------------------------------
def agrupar_em_blocos(linhas, primeira_linha_de_dados):
    """
    Percorre a planilha e devolve uma lista de blocos já interpretados (ainda sem filtro de curso).
    Linhas totalmente vazias entre os blocos são ignoradas.
    """
    blocos, bloco, codigo_atual = [], None, None
    for indice in range(primeira_linha_de_dados, len(linhas)):
        numero_da_linha = indice + 1                                   # numeração do Excel (começa em 1)
        linha = (linhas[indice] + [""] * TOTAL_DE_COLUNAS)[:TOTAL_DE_COLUNAS]
        docente, disciplina = linha[COLUNA["docente"]], linha[COLUNA["disciplina"]]

        if disciplina and docente:                                     # começa uma nova turma
            codigo, nome = separar_codigo_e_nome(disciplina)
            if codigo is None:
                raise ErroDeLayout(f'Linha {numero_da_linha}: a disciplina "{disciplina}" não está no formato "CÓDIGO - Nome".')
            codigo_atual = codigo
            bloco = {"linha": numero_da_linha, "codigo": codigo, "nome": nome, "disciplina_original": disciplina,
                     "docentes": separar_docentes(docente), "tipo_de_oferta": linha[COLUNA["periodo"]],
                     "horas": numero_ou_none(linha[COLUNA["horas"]]), "abrir": linha[COLUNA["abrir"]],
                     "restricoes": [], "numeros": [], "cruzados": [], "vagas_por_curso": [],
                     "aulas": [], "aulas_ilegiveis": []}
            blocos.append(bloco)
        elif disciplina:                                               # mesma turma, listada sob outro código
            if bloco is None:
                raise ErroDeLayout(f"Linha {numero_da_linha}: disciplina sem docente antes de qualquer turma.")
            codigo, nome = separar_codigo_e_nome(disciplina)
            if codigo is None:
                raise ErroDeLayout(f'Linha {numero_da_linha}: a disciplina "{disciplina}" não está no formato "CÓDIGO - Nome".')
            codigo_atual = codigo
            bloco["cruzados"].append({"codigo": codigo, "nome": nome, "tipo_de_oferta": linha[COLUNA["periodo"]]})
        elif docente:                                                  # docente sem disciplina: outro docente da mesma turma
            if bloco is None:
                raise ErroDeLayout(f"Linha {numero_da_linha}: docente ({docente}) antes de qualquer turma.")
            for nome_do_docente in separar_docentes(docente):
                if nome_do_docente not in bloco["docentes"]:
                    bloco["docentes"].append(nome_do_docente)
        if bloco is None:
            continue                                                   # linhas antes da primeira turma

        numero_siga = linha[COLUNA["numero_siga"]]                     # vale para o código da linha de disciplina mais recente
        if numero_siga and (codigo_atual, numero_siga) not in bloco["numeros"]:
            bloco["numeros"].append((codigo_atual, numero_siga))
        restricao = linha[COLUNA["restricao"]]
        if restricao and sem_acentos(restricao).casefold() != "nao":
            for sigla in re.split(r"\s*[,;/]\s*", restricao):
                if sigla and sigla not in bloco["restricoes"]:
                    bloco["restricoes"].append(sigla)
        if linha[COLUNA["curso"]]:                                     # uma linha da lista TURMA: curso com vaga
            codigo_do_curso, nome_do_curso = separar_codigo_e_nome(linha[COLUNA["curso"]])
            bloco["vagas_por_curso"].append({
                "curso": codigo_do_curso or linha[COLUNA["curso"]], "nome": nome_do_curso,
                "vagas": numero_ou_none(linha[COLUNA["vagas_siga"]]), "listada_em": codigo_atual})
        aula, ilegivel = interpretar_aula(linha, codigo_atual)         # uma linha da lista AULAS
        if aula:
            bloco["aulas"].append(aula)
        elif ilegivel:
            bloco["aulas_ilegiveis"].append(ilegivel)
    return blocos


# ----------------------------------------------------------------------------------------------
# Construção do JSON
# ----------------------------------------------------------------------------------------------
def carregar_curriculo(caminho_informado):
    """Currículo informado, ou o mais recente que estiver na pasta atual / em grades_curricular/."""
    if caminho_informado:
        return json.loads(Path(caminho_informado).read_text(encoding="utf-8"))
    candidatos = sorted(Path(".").glob("curriculo_*.json")) + sorted(Path("grades_curricular").glob("curriculo_*.json"))
    return json.loads(candidatos[-1].read_text(encoding="utf-8")) if candidatos else None


def horas_dos_encontros(aulas):
    return sum((a["fim_min"] - a["inicio_min"]) / 60 for a in aulas)


def montar_turma(bloco, curriculo):
    alias = curriculo.get("alias_codigo", {}) if curriculo else {}
    categoria, periodo, numero = interpretar_tipo_de_oferta(bloco["tipo_de_oferta"])
    situacao = SITUACAO_PELO_ABRIR.get(sem_acentos(bloco["abrir"]).upper(), "pendente")
    # numeros_siga: todos os números da turma, na ordem das linhas. Cada código cruzado guarda o primeiro número que aparece sob ele.
    primeiro_numero = {}
    for codigo, numero_siga in bloco["numeros"]:
        primeiro_numero.setdefault(codigo, numero_siga)
    cruzados = [dict(c, numero_siga=primeiro_numero.get(c["codigo"])) for c in bloco["cruzados"]]
    numeros_siga = list(dict.fromkeys(numero_siga for _, numero_siga in bloco["numeros"]))
    return {
        "codigo": bloco["codigo"], "nome": bloco["nome"], "codigos_cruzados": cruzados, "docentes": bloco["docentes"],
        "tipo_de_oferta": bloco["tipo_de_oferta"], "categoria": categoria, "periodo_recomendado": periodo,
        "numero_da_turma": numero, "horas_semanais": bloco["horas"], "numeros_siga": numeros_siga,
        "abrir": bloco["abrir"] or None, "situacao": situacao, "restrita_aos_cursos": bloco["restricoes"],
        "vagas_por_curso": bloco["vagas_por_curso"], "aulas": bloco["aulas"],
        "horario_completo": bool(bloco["aulas"]) and not bloco["aulas_ilegiveis"],
        "linha_na_planilha": bloco["linha"],
        "_codigo_no_curriculo": alias.get(bloco["codigo"], bloco["codigo"]),
        "_ilegiveis": bloco["aulas_ilegiveis"], "_disciplina_original": bloco["disciplina_original"],
    }


def atribuir_ids(turmas):
    """id = CÓDIGO-número. Sem número na planilha (eletivas etc.), numera na ordem em que aparecem; nunca repete."""
    usados, contador = set(), {}
    for turma in turmas:
        codigo = turma["codigo"]
        contador[codigo] = contador.get(codigo, 0) + 1
        numero = turma["numero_da_turma"] or contador[codigo]
        while f"{codigo}-{numero}" in usados:
            numero += 1
        turma["id"] = f"{codigo}-{numero}"
        usados.add(turma["id"])


def periodo_do_nome_do_arquivo(caminho):
    encontrado = re.search(r"(20\d{2})[-_.](\d)", Path(caminho).name)
    return f"{encontrado.group(1)}-{encontrado.group(2)}" if encontrado else None


def extrair_ofertas(caminho, curriculo=None, periodo=None, curso="BCC", todas=False, aba="Turmas"):
    """Lê a planilha e devolve o dicionário de ofertas (_meta, turmas, avisos), pronto para virar JSON."""
    periodo = periodo or periodo_do_nome_do_arquivo(caminho)
    if not periodo:
        raise ErroDeLayout("Não consegui descobrir o período pelo nome do arquivo. Use --periodo AAAA-N (ex.: 2027-1).")
    linhas = ler_linhas(caminho, aba)
    blocos = agrupar_em_blocos(linhas, validar_layout(linhas))

    # "ICP000 - Sem Disciplina" são vagas reservadas da pós-graduação, sem disciplina real: ficam de fora da contagem.
    reais = [b for b in blocos if b["codigo"] != "ICP000"]
    turmas = [montar_turma(b, curriculo) for b in reais]
    atribuir_ids(turmas)                    # numera antes de filtrar, para o id não depender do curso escolhido

    ignoradas = {"sem_vaga_para_o_curso": 0, "restrita_a_outro_curso": 0}
    exportadas = []
    for turma in turmas:
        if not todas:
            if not any(v["curso"].upper().startswith(curso.upper()) for v in turma["vagas_por_curso"]):
                ignoradas["sem_vaga_para_o_curso"] += 1
                continue
            restricoes = turma["restrita_aos_cursos"]
            if restricoes and not any(r.upper().startswith(curso.upper()) for r in restricoes):
                ignoradas["restrita_a_outro_curso"] += 1
                continue
        exportadas.append(turma)

    # --- avisos (só das turmas exportadas e não canceladas) ---
    sem_horario, horas_nao_somam, do_curriculo = [], [], []
    disciplinas = curriculo["disciplinas"] if curriculo else {}
    for turma in exportadas:
        if turma["situacao"] == "cancelada":
            continue
        base = {"turma": turma["id"], "linha": turma["linha_na_planilha"]}
        if turma["_ilegiveis"]:
            sem_horario.append({"tipo": "horario_ilegivel", **base,
                                "detalhe": f'{turma["codigo"]}: horário ilegível na planilha ({"; ".join(turma["_ilegiveis"])})'})
        elif not turma["aulas"]:
            sem_horario.append({"tipo": "turma_sem_horario", **base, "detalhe": turma["_disciplina_original"]})
        declaradas = turma["horas_semanais"]
        if declaradas is not None and turma["aulas"] and abs(horas_dos_encontros(turma["aulas"]) - declaradas) > 1e-9:
            horas_nao_somam.append({"tipo": "aulas_nao_somam_as_horas", **base,
                                    "detalhe": f'{turma["codigo"]}: declara {declaradas:g} h/semana, '
                                               f'mas os encontros listados somam {horas_dos_encontros(turma["aulas"]):g} h'})
    for turma in exportadas:
        if turma["situacao"] == "cancelada":
            continue
        base = {"turma": turma["id"], "linha": turma["linha_na_planilha"]}
        if turma["_codigo_no_curriculo"] != turma["codigo"]:
            do_curriculo.append({"tipo": "codigo_antigo", **base,
                                 "detalhe": f'{turma["codigo"]} equivale a {turma["_codigo_no_curriculo"]} no currículo'})
        carga = disciplinas.get(turma["_codigo_no_curriculo"], {}).get("carga_horaria")
        # sem encontros (ex.: atividade de extensão) não há horas semanais para comparar com a carga do currículo
        if carga and turma["aulas"] and turma["horas_semanais"] is not None and abs(carga / 15 - turma["horas_semanais"]) > 1e-9:
            do_curriculo.append({"tipo": "horas_diferentes_do_curriculo", **base,
                                 "detalhe": f'planilha: {turma["horas_semanais"]:g} h/semana; currículo: {carga:g} h ({carga / 15:g} h/semana)'})

    # --- campos finais, na ordem do JSON que o motor já conhece (descarta os campos auxiliares que começam com _) ---
    exportadas = [{**{campo: t[campo] for campo in CAMPOS_DA_TURMA}, "id": t["id"], "codigo_no_curriculo": t["_codigo_no_curriculo"]}
                  for t in exportadas]

    aviso_da_planilha = next((linha[0] for linha in linhas[:3] if linha and linha[0]), "")
    return {
        "_meta": {
            "periodo": periodo, "curso_filtrado": None if todas else curso, "arquivo_de_origem": Path(caminho).name,
            "gerado_em": datetime.now().isoformat(timespec="seconds"), "aviso_da_planilha": aviso_da_planilha,
            "turmas_na_planilha": len(turmas), "turmas_exportadas": len(exportadas),
            "turmas_ignoradas": ignoradas, "turmas_com_codigos_cruzados": sum(1 for t in exportadas if t["codigos_cruzados"]),
            "placeholders_sem_disciplina": len(blocos) - len(reais), "legenda": LEGENDA,
        },
        "turmas": exportadas,
        "avisos": sem_horario + horas_nao_somam + do_curriculo,
    }


# ----------------------------------------------------------------------------------------------
# Linha de comando
# ----------------------------------------------------------------------------------------------
def main():
    analisador = argparse.ArgumentParser(description="Converte a planilha de ofertas (.xlsx ou .csv) no JSON do motor.")
    analisador.add_argument("planilha", help="arquivo .xlsx (aba Turmas) ou .csv da aba Turmas")
    analisador.add_argument("--curriculo", help="currículo em JSON (normaliza códigos antigos e confere as horas)")
    analisador.add_argument("--periodo", help="ex.: 2027-1 (padrão: lido do nome do arquivo)")
    analisador.add_argument("--curso", default="BCC", help="sigla do curso que filtra as turmas (padrão BCC)")
    analisador.add_argument("--todas", action="store_true", help="exporta todas as turmas, sem filtrar por curso")
    analisador.add_argument("--aba", default="Turmas", help="aba do .xlsx (padrão Turmas)")
    analisador.add_argument("--saida", help="arquivo de saída (padrão ofertas_<período>.json)")
    argumentos = analisador.parse_args()

    try:
        curriculo = carregar_curriculo(argumentos.curriculo)
        if curriculo is None:
            print("Aviso: nenhum currículo encontrado; códigos antigos não serão normalizados "
                  "e as horas não serão conferidas. Use --curriculo.", file=sys.stderr)
        ofertas = extrair_ofertas(argumentos.planilha, curriculo, argumentos.periodo, argumentos.curso, argumentos.todas, argumentos.aba)
    except ErroDeLayout as erro:
        sys.exit(f"Erro: {erro}")

    saida = Path(argumentos.saida or f'ofertas_{ofertas["_meta"]["periodo"]}.json')
    saida.write_text(json.dumps(ofertas, ensure_ascii=False, indent=1), encoding="utf-8")
    meta = ofertas["_meta"]
    situacoes = {}
    for turma in ofertas["turmas"]:
        situacoes[turma["situacao"]] = situacoes.get(turma["situacao"], 0) + 1
    print(f'{meta["periodo"]}: {meta["turmas_na_planilha"]} turmas na planilha, {meta["turmas_exportadas"]} exportadas '
          f'({", ".join(f"{n} {s}" for s, n in sorted(situacoes.items()))}); ignoradas: {meta["turmas_ignoradas"]}.')
    print(f'{len(ofertas["avisos"])} aviso(s).' + ("" if not ofertas["avisos"] else " Veja o campo \"avisos\" do JSON."))
    print(f"Salvo em {saida}")


if __name__ == "__main__":
    main()

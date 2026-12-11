#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Padronização de modelos de laudo do Autolac (RTF da tabela MODELO_LAUDO) para
QUALQUER cliente, a partir de um PERFIL DE PADRÃO (arquivo .json).

O perfil diz como o laudo deve ficar:
  - fonte;
  - título: tamanho e negrito;
  - Data Coleta / Material / Método: tamanho, negrito, ordem e rótulos
    (sempre um por linha);
  - linha de resultado: tamanho e negrito do rótulo, do resultado e da unidade;
  - resultados anteriores: tamanho e tabulações;
  - valor de referência: tamanho, rótulo e posição do V00X ("abaixo" ou "ao_lado");
  - observação e linha em branco: tamanho.
Tamanhos em pontos (como no Word). Ver perfis/lip_hemato.json.

O perfil pode ser escrito à mão ou EXTRAÍDO de um laudo modelo que o cliente
goste (ex.: o LIP do HEMATO).

Uso
  1. Exportar os modelos do cliente no SSMS (Tools > Options > Query Results >
     SQL Server > Results to Grid > XML data = Unlimited):
       SELECT EXAME, ID_TIPO, LAYOUT, LAYOUT_CONDICAO, LAYOUT_CONDICAO2,
              LAYOUT_CONDICAO3, LAYOUT_CONDICAO4
         FROM MODELO_LAUDO FOR XML PATH('m'), ROOT('modelos')
     Clicar no link do resultado e salvar (Ctrl+S) como modelos_<cliente>.xml

  2. Montar o perfil, de um destes jeitos:
       a) extrair de um exame modelo do próprio XML:
          python padroniza_laudos.py --extrair-perfil --xml modelos.xml --exame LIP --saida perfis/cliente.json
       b) extrair de um arquivo .rtf modelo:
          python padroniza_laudos.py --extrair-perfil --rtf modelo.rtf --saida perfis/cliente.json
       c) copiar perfis/lip_hemato.json e editar os valores.

  3. Ver como o laudo fica com o perfil (laudo de exemplo com valores fictícios):
       python padroniza_laudos.py --amostra --perfil perfis/cliente.json
       -> amostra_<perfil>.rtf (abrir no WordPad/Word ou mandar para o cliente)

  4. Simular e gerar os scripts:
       python padroniza_laudos.py --xml modelos.xml --perfil perfis/cliente.json --cliente NOME
       -> previa_NOME/ (antes/depois de cada laudo + revisar_manual.txt)
       -> padroniza_NOME_BACKUP.sql, padroniza_NOME_APLICAR.sql, padroniza_NOME_DESFAZER.sql

  5. Conferir as prévias e, no SSMS do cliente, rodar BACKUP e depois APLICAR.

O script nunca se conecta ao banco do cliente. Laudos que ele não reconhece
(urina, hemograma, culturas, textos fixos etc.) NÃO são alterados e vão para
a lista de revisão manual.
"""

import copy
import json
import re
import shutil
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ENCODING = 'cp1252'
CRLF = '\r\n'

CHAVES = ('EXAME', 'ID_TIPO')           # identificam a linha de MODELO_LAUDO
COLUNAS_LAYOUT = ('LAYOUT', 'LAYOUT_CONDICAO', 'LAYOUT_CONDICAO2',
                  'LAYOUT_CONDICAO3', 'LAYOUT_CONDICAO4')

# perfil padrão (= LIP do HEMATO); campos ausentes num perfil vêm daqui
PERFIL_PADRAO = {
    'nome': 'padrão',
    'fonte': 'Courier New',
    'titulo': {'tamanho': 14, 'negrito': True},
    'cabecalho': {
        'tamanho': 8, 'rotulo_negrito': False, 'valor_negrito': False,
        'ordem': ['coleta', 'material', 'metodo'],
        'rotulos': {'coleta': 'Data Coleta:', 'material': 'Material:', 'metodo': 'Método:'},
    },
    'resultado': {'tamanho': 12, 'rotulo_negrito': False, 'valor_negrito': True,
                  'unidade_negrito': False},
    'anteriores': {'tamanho': 8, 'tabulacoes': [6243, 7662, 9081]},
    'referencia': {'tamanho': 8, 'rotulo': 'Valor de Referência:', 'rotulo_negrito': False,
                   'posicao': 'abaixo'},
    'observacao': {'tamanho': 8},
    'linha_em_branco': 10,
}


# ============================================================ leitura do RTF
class Paragrafo:
    def __init__(self):
        self.tabs = ()
        self.runs = []          # [(texto, negrito, fs, fonte, cor)]
        self.fim = (24, 0)      # (fs, fonte) no \par — define altura de linha vazia

    @property
    def texto(self):
        return ''.join(r[0] for r in self.runs)

    def formato_em(self, pos):
        """Run (texto, negrito, fs, fonte, cor) que contém o caractere pos."""
        ini = 0
        for r in self.runs:
            if ini <= pos < ini + len(r[0]):
                return r
            ini += len(r[0])
        return self.runs[-1] if self.runs else None


TOKEN = re.compile(
    r"\\([a-zA-Z]+)(-?\d+)? ?"      # palavra de controle
    r"|\\'([0-9a-fA-F]{2})"         # \'xx
    r"|\\(.)"                       # símbolo de controle (\{ \} \\ \~ \*)
    r"|([{}])"
    r"|[\r\n]+"
    r"|([^\\{}\r\n]+)", re.S)

DESTINOS_IGNORADOS = {'fonttbl', 'colortbl', 'stylesheet', 'info', 'pict',
                      'header', 'footer', 'listtable', 'listoverridetable'}

RE_FONTE = re.compile(r'\{\\f(\d+)(?:\\[a-z]+-?\d*)*\s*([^;{}\\]*);\}')


def le_rtf(rtf):
    """Lista de parágrafos com texto e formatação (negrito, fs, fonte, cor)."""
    paras, atual = [], Paragrafo()
    st = {'b': False, 'fs': 24, 'f': 0, 'cf': 0, 'skip': False}
    pilha, tabs = [], []
    inicio_grupo = False
    pular_uc = 0

    def texto(t):
        nonlocal pular_uc
        if st['skip'] or not t:
            return
        if pular_uc:
            corte = min(pular_uc, len(t))
            t, pular_uc = t[corte:], pular_uc - corte
            if not t:
                return
        atual.runs.append((t, st['b'], st['fs'], st['f'], st['cf']))

    def fecha_paragrafo():
        nonlocal atual
        if st['skip']:
            return
        atual.tabs = tuple(tabs)
        atual.fim = (st['fs'], st['f'])
        paras.append(atual)
        atual = Paragrafo()

    for m in TOKEN.finditer(rtf):
        palavra, param, hexa, simb, chave, txt = m.groups()
        primeiro = inicio_grupo
        inicio_grupo = False
        if chave == '{':
            pilha.append(dict(st))
            inicio_grupo = True
        elif chave == '}':
            if pilha:
                st.update(pilha.pop())
        elif palavra:
            if primeiro and palavra in DESTINOS_IGNORADOS:
                st['skip'] = True
            n = int(param) if param is not None else None
            if palavra in ('par', 'line'):
                fecha_paragrafo()
            elif palavra == 'tab':
                texto('\t')
            elif palavra == 'pard':
                tabs = []
            elif palavra == 'tx' and n is not None:
                tabs.append(n)
            elif palavra == 'b':
                st['b'] = n is None or n != 0
            elif palavra == 'fs' and n is not None:
                st['fs'] = n
            elif palavra == 'f' and n is not None:
                st['f'] = n
            elif palavra == 'cf' and n is not None:
                st['cf'] = n
            elif palavra == 'plain':
                st.update(b=False, fs=24, f=0)
            elif palavra == 'u' and n is not None:
                texto(chr(n % 65536))
                pular_uc = 1
        elif hexa:
            if pular_uc:
                pular_uc -= 1
            else:
                texto(bytes([int(hexa, 16)]).decode(ENCODING, errors='replace'))
        elif simb:
            if simb == '*':
                st['skip'] = True
            elif simb in '{}\\':
                texto(simb)
            elif simb == '~':
                texto(' ')
        elif txt:
            texto(txt)
    if atual.runs and atual.texto.strip():
        fecha_paragrafo()
    return paras


def fontes_do_rtf(rtf):
    return {int(n): nome.strip() for n, nome in RE_FONTE.findall(rtf)}


def assinatura(paras, rtf):
    """Aparência do laudo, para saber se já está no padrão (ignora quebras de
    linha do arquivo e comandos RTF redundantes)."""
    fontes = {n: nome.lower() for n, nome in fontes_do_rtf(rtf).items()}
    out = []
    for p in paras:
        runs = []
        for t, b, fs, f, cf in p.runs:
            f = fontes.get(f, f)            # compara pelo nome da fonte
            fmt = (fs, f) if not t.strip() else (b, fs, f, cf)
            if runs and runs[-1][1] == fmt:
                runs[-1] = (runs[-1][0] + t, fmt)
            else:
                runs.append((t, fmt))
        fim = (p.fim[0], fontes.get(p.fim[1], p.fim[1]))
        out.append((p.tabs, tuple(runs), fim if not runs else None))
    return out


# ======================================================= reconhecimento
P_COLETA = re.compile(r'(?:(?:Data\s+(?:d[aeo]\s+)?)?Colh?eta\s*:?\s*)?\[DATACOLETA\]', re.I)
P_MATERIAL = re.compile(r'(?:Material(?:\s+Biol[óo]gico)?\s*:?\s*)?\[MATERIAL\]', re.I)
P_METODO = re.compile(r'(?:M[ée]todo\s*:?\s*)?\[METODO\]', re.I)
P_RA_CAB = re.compile(r'\{\$(P\d+)\}\[([^\]]*Anterior[^\]]*)\](?:\{%\})?', re.I)
P_RA_DATAS = re.compile(
    r'(?:\{\$(P\d+)\}\[)?(R\d{3})_RA_D1\]?((?:\s*\2_RA_D\d)*)\s*(\{%\})?')
P_RA_VALORES = re.compile(r'(R\d{3})_RA_R1((?:\s*\1_RA_R\d)*)')
P_REF = re.compile(r'Valor(?:es)?\s+(?:de\s+)?Refer[êe]ncias?\s*:?', re.I)
P_V = re.compile(r'(?<![A-Za-z0-9_])V\d{3}(?![A-Za-z0-9_])')
P_R = re.compile(r'(?<![A-Za-z0-9_])R\d{3}(?![A-Za-z0-9_])')
P_OBS = re.compile(r'\[OBSERVACAO\](?:\{%\})?')
P_RESULT = re.compile(
    r'(?P<rotulo>.*?)\s*(?<![A-Za-z0-9_])(?P<r>R\d{3})(?![A-Za-z0-9_])\s*(?P<unid>.*)', re.S)
P_LIXO = re.compile(r'[\[\]{}$]|(?<![A-Za-z0-9_])[RV]\d{3}')

MARCA_REGRA = '//COMENTARIO E REGRA'
MARCA_FIM_REGRA = '//FINAL COMENTARIO E REGRA'


class NaoReconhecido(Exception):
    pass


def interpreta(paras):
    """Extrai as peças do laudo. Lança NaoReconhecido se sobrar texto estranho."""
    m = {'titulo': None, 'coleta': False, 'material': False, 'metodo': False,
         'ra_cab': None, 'itens': [], 'ra_val': {}, 'ra_dat': {}, 'obs': False,
         'regra': []}
    em_regra = False
    for p in paras:
        txt = p.texto
        limpo = txt.strip()
        if MARCA_REGRA in txt and MARCA_FIM_REGRA not in txt:
            em_regra = True
        if em_regra:
            m['regra'].append(limpo)
            if MARCA_FIM_REGRA in txt:
                em_regra = False
            continue
        if not limpo:
            continue
        if m['titulo'] is None:
            if P_LIXO.search(limpo.replace('[NOMEEXAME]', '')):
                raise NaoReconhecido(f'título inesperado: {limpo!r}')
            m['titulo'] = re.sub(r'\s+', ' ', limpo)
            continue

        achados = []        # (posição, item)

        def tira(padrao, fazer):
            nonlocal txt
            def troca(mm):
                fazer(mm)
                return '\t' * len(mm.group(0))   # mantém as posições
            txt = padrao.sub(troca, txt)

        tira(P_RA_CAB, lambda mm: m.__setitem__('ra_cab', (mm.group(1),)))
        tira(P_RA_DATAS, lambda mm: m['ra_dat'].__setitem__(
            mm.group(2), (mm.group(1), [mm.group(2) + '_RA_D1'] + re.findall(r'R\d{3}_RA_D\d', mm.group(3)))))
        tira(P_RA_VALORES, lambda mm: m['ra_val'].__setitem__(
            mm.group(1), [mm.group(1) + '_RA_R1'] + re.findall(r'R\d{3}_RA_R\d', mm.group(2))))
        tira(P_COLETA, lambda mm: m.__setitem__('coleta', True))
        tira(P_MATERIAL, lambda mm: m.__setitem__('material', True))
        tira(P_METODO, lambda mm: m.__setitem__('metodo', True))
        tira(P_OBS, lambda mm: m.__setitem__('obs', True))
        tira(P_REF, lambda mm: achados.append((mm.start(), ('ref',))))
        tira(P_V, lambda mm: achados.append((mm.start(), ('v', mm.group(0)))))

        # o que sobrou, separado por tabulação, tem que ser linha de resultado
        pos = 0
        for pedaco in txt.split('\t'):
            ini = pos
            pos += len(pedaco) + 1
            if not pedaco.strip():
                continue
            r = P_RESULT.fullmatch(pedaco.strip())
            rot = r and re.sub(r'\s+', ' ', r['rotulo'])
            uni = r and re.sub(r'\s+', ' ', r['unid'])
            if not r or P_LIXO.search(rot.replace(r['r'] + '_DESCRICAO', '')) \
                    or P_LIXO.search(uni.replace(r['r'] + '_UNIDADE', '')):
                raise NaoReconhecido(f'texto não reconhecido: {pedaco.strip()!r}')
            if re.fullmatch(r'Material\s*\.*:?', rot, re.I) and not uni:
                m['material'] = r['r']          # "Material: R001" -> linha do material
                continue
            achados.append((ini, ('res', r['r'], rot, uni)))
        m['itens'].extend(item for _, item in sorted(achados, key=lambda a: a[0]))

    if em_regra:
        raise NaoReconhecido('bloco de regra sem //FINAL COMENTARIO E REGRA')
    if m['titulo'] is None:
        raise NaoReconhecido('laudo vazio')
    resultados = [i[1] for i in m['itens'] if i[0] == 'res']
    if not resultados:
        raise NaoReconhecido('nenhum resultado Rxxx no corpo')
    if len(resultados) != len(set(resultados)):
        raise NaoReconhecido('resultado repetido no corpo')
    for r in list(m['ra_val']) + list(m['ra_dat']):
        if r not in resultados:
            raise NaoReconhecido(f'resultados anteriores de {r} sem a linha de {r}')
    return m


# ========================================================= perfil
def mescla(base, extra):
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = mescla(out[k], v)
        else:
            out[k] = v
    return out


def perfil_de_dict(d):
    """Completa com o padrão e valida. Lança ValueError se inválido."""
    if not isinstance(d, dict):
        raise ValueError('Perfil inválido: esperado um objeto JSON')
    perfil = mescla(PERFIL_PADRAO, d)
    valida_perfil(perfil)
    return perfil


def carrega_perfil(arq):
    return perfil_de_dict(json.loads(Path(arq).read_text(encoding='utf-8-sig')))


def valida_perfil(p):
    def falha(erros):
        raise ValueError('Perfil inválido:\n  ' + '\n  '.join(erros))

    erros = [f'"{k}" deve ser um objeto' for k, v in PERFIL_PADRAO.items()
             if isinstance(v, dict) and not isinstance(p.get(k), dict)]
    if erros:
        falha(erros)
    hc = p['cabecalho']
    campos = {'coleta', 'material', 'metodo'}
    if not isinstance(hc.get('rotulos'), dict) or not isinstance(hc.get('ordem'), list) \
            or not all(isinstance(c, str) for c in hc['ordem']):
        falha(['cabecalho.rotulos deve ser objeto e cabecalho.ordem, lista de nomes'])
    if not isinstance(p.get('fonte'), str) or not re.fullmatch(r'[A-Za-z0-9 ._-]{1,40}', p['fonte']):
        erros.append('fonte inválida')
    for caminho, booleanos in (('titulo', ('negrito',)),
                               ('cabecalho', ('rotulo_negrito', 'valor_negrito')),
                               ('resultado', ('rotulo_negrito', 'valor_negrito', 'unidade_negrito')),
                               ('referencia', ('rotulo_negrito',))):
        for c in booleanos:
            if not isinstance(p[caminho].get(c), bool):
                erros.append(f'{caminho}.{c} deve ser true ou false')
    for k, v in [(c, hc['rotulos'].get(c)) for c in campos] + [('referencia', p['referencia'].get('rotulo'))]:
        if not isinstance(v, str) or not v.strip() or len(v) > 60 or re.search(r'[\\{}\[\]$%\r\n]', v):
            erros.append(f'rótulo "{k}" inválido (vazio, longo demais ou com \\ {{ }} [ ] $ %)')
    tabs = p['anteriores'].get('tabulacoes')
    if not isinstance(tabs, list) or len(tabs) > 10 or \
            not all(isinstance(t, int) and 0 < t < 20000 for t in tabs) or tabs != sorted(tabs):
        erros.append('anteriores.tabulacoes deve ser uma lista crescente de até 10 posições (twips)')
    if not isinstance(p.get('linha_em_branco'), (int, float)) or not 4 <= p['linha_em_branco'] <= 72:
        erros.append('linha_em_branco inválida')
    if p['referencia'].get('posicao') not in ('abaixo', 'ao_lado'):
        erros.append('referencia.posicao deve ser "abaixo" ou "ao_lado"')
    if sorted(hc['ordem']) != sorted(campos):
        erros.append(f'cabecalho.ordem deve ter exatamente {sorted(campos)}')
    for caminho in ('titulo', 'cabecalho', 'resultado', 'anteriores', 'referencia', 'observacao'):
        t = p[caminho].get('tamanho')
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not 4 <= t <= 72:
            erros.append(f'{caminho}.tamanho inválido: {t!r}')
    if erros:
        falha(erros)


def pt(fs):
    """meio-ponto do RTF -> pontos (int quando inteiro)."""
    v = fs / 2
    return int(v) if v == int(v) else v


# ========================================================= montagem do padrão
def esc(t):
    out = []
    for ch in t:
        if ch in '\\{}':
            out.append('\\' + ch)
        elif ch == '\t':
            out.append(r'\tab ')
        elif ord(ch) < 128:
            out.append(ch)
        else:
            try:
                out.append(''.join(f"\\'{b:02x}" for b in ch.encode(ENCODING)))
            except UnicodeEncodeError:
                out.append(f'\\u{ord(ch)}?')
    return ''.join(out)


def fs(pontos):
    return str(int(round(float(pontos) * 2)))


def neg(sim):
    return r'\b' if sim else r'\b0'


def cabecalho_rtf(perfil):
    return (
        r'{\rtf1\ansi\ansicpg1252\deff0\nouicompat\deflang1046'
        r'{\fonttbl{\f0\fnil\fcharset0 ' + esc(perfil['fonte']) + ';}}' + CRLF +
        r'{\colortbl ;\red0\green0\blue0;\red0\green0\blue255;}' + CRLF +
        r'{\*\generator Riched20 10.0.26100}\viewkind4\uc1 ' + CRLF
    )


def monta(m, perfil):
    p = perfil
    T = fs(p['titulo']['tamanho'])
    C = fs(p['cabecalho']['tamanho'])
    R = fs(p['resultado']['tamanho'])
    A = fs(p['anteriores']['tamanho'])
    RF = fs(p['referencia']['tamanho'])
    O = fs(p['observacao']['tamanho'])
    E = fs(p['linha_em_branco'])
    tabs = p['anteriores']['tabulacoes'] or []
    tx1 = r'\tx' + str(tabs[0]) if tabs else ''
    tx_todas = ''.join(r'\tx' + str(t) for t in tabs)

    L = [r'\pard' + neg(p['titulo']['negrito']) + r'\f0\fs' + T + ' ' + esc(m['titulo']) + r'\par']

    # Data Coleta / Material / Método, um por linha
    hc = p['cabecalho']
    rn, vn = hc['rotulo_negrito'], hc['valor_negrito']
    variavel = {'coleta': '[DATACOLETA]', 'metodo': '[METODO]',
                'material': m['material'] if isinstance(m['material'], str) else '[MATERIAL]'}
    cab = []
    for campo in hc['ordem']:
        if not m[campo]:
            continue
        rot = esc(hc['rotulos'][campo])
        if rn == vn:
            linha = rot + ' ' + variavel[campo]
        else:
            linha = neg(rn) + ' ' + rot + ' ' + neg(vn) + ' ' + variavel[campo]
        if campo == 'coleta':
            linha += r'\tab'
        cab.append(linha + r'\par')
    if m['ra_cab']:
        cab.append(r'\tab\cf0' + (r'\b0' if rn or vn else '') + r'\fs' + E + r'\{$' + m['ra_cab'][0] +
                   r'\}[\fs' + A + r' Resultados Anteriores:\fs' + E + r' ]\f0\par')
    if cab:
        cab[0] = r'\pard' + tx1 + r'\cf1' + neg(rn) + r'\f0\fs' + C + ' ' + cab[0]
        L += cab

    # resultados e referências
    hr, href = p['resultado'], p['referencia']
    rot_ref = r'\cf0' + neg(href['rotulo_negrito']) + r'\f0\fs' + RF + ' ' + esc(href['rotulo'])
    itens = m['itens']
    ultimo, pular = None, False
    for i, item in enumerate(itens):
        if pular:
            pular = False
            ultimo = item[0]
            continue
        if item[0] == 'res':
            _, r, rot, uni = item
            linha = r'\pard' + tx_todas + r'\cf0' + neg(hr['rotulo_negrito']) + r'\f0\fs' + R + ' '
            linha += (esc(rot) + ' ' if rot else '') + neg(hr['valor_negrito']) + ' ' + r
            if uni:
                un = hr['unidade_negrito']
                linha += neg(un) + '  ' + esc(uni) + ' ' + (r'\b0 ' if un else '')
            else:
                linha += r'\b0 '
            if r in m['ra_val']:
                linha += r'\fs' + E + r'\tab\cf1\fs' + A + ' ' + r'\tab '.join(m['ra_val'][r])
            L.append(linha + r'\cf0\f0\fs' + E + r'\par')
            if r in m['ra_dat']:
                rot_p, datas = m['ra_dat'][r]
                if rot_p:
                    d = r'\{$' + rot_p + r'\}[' + datas[0] + ']' + ''.join(r'\tab ' + x for x in datas[1:]) + r'\{%\}'
                else:
                    d = r'\tab '.join(datas)
                L.append(r'\tab\cf1\f0\fs' + A + (' ' if not rot_p else '') + d + r'\par')
        elif item[0] == 'ref' or (item[0] == 'v' and ultimo not in ('ref', 'v')):
            v = item[1] if item[0] == 'v' else None
            if v is None and i + 1 < len(itens) and itens[i + 1][0] == 'v':
                proximo_v = itens[i + 1][1]
            else:
                proximo_v = None
            if href['posicao'] == 'ao_lado' and (v or proximo_v):
                L.append(rot_ref + r' \b0 ' + (v or proximo_v) + r'\cf2\b\par')
                pular = proximo_v is not None
            else:
                L.append(rot_ref + r'\tab\par')
                if v:
                    L.append(r'\cf0\b0\f0\fs' + RF + ' ' + v + r'\cf2\b\par')
        else:   # V00X seguinte
            L.append(r'\cf0\b0\f0\fs' + RF + ' ' + item[1] + r'\cf2\b\par')
        ultimo = item[0]

    L.append(r'\pard\cf0\b0\f0\fs' + E + r'\par')
    if m['obs']:
        L.append(r'\f0\fs' + O + r' [OBSERVACAO]\{%\}\cf2\b\par')
    if m['regra']:
        L.append(r'\cf2\b\f0\fs' + O + ' ' + esc(m['regra'][0]) + r'\par')
        L += [esc(x) + r'\par' for x in m['regra'][1:]]
    L += [r'\cf0\b0\f0\fs' + E + r'\par', r'\par', r'\pard\par', '}', '']
    return cabecalho_rtf(perfil) + CRLF.join(L)


def padroniza(rtf, perfil):
    """Retorna (novo_rtf | None se já está no padrão). Lança NaoReconhecido."""
    paras = le_rtf(rtf)
    novo = monta(interpreta(paras), perfil)
    if assinatura(le_rtf(novo), novo) == assinatura(paras, rtf):
        return None
    return novo


# ================================================ extrair perfil de um modelo
def extrai_perfil(rtf, nome='extraído'):
    """Lê um laudo modelo e devolve (perfil, avisos). O que não aparecer no
    modelo fica com o valor do perfil padrão e é avisado."""
    paras = le_rtf(rtf)
    fontes = fontes_do_rtf(rtf)
    perfil = copy.deepcopy(PERFIL_PADRAO)
    perfil['nome'] = nome
    achou = set()

    def primeiro_visivel(par, ini, fim):
        """Formato do 1º caractere não branco em par.texto[ini:fim]."""
        for k in range(ini, fim):
            if not par.texto[k].isspace():
                return par.formato_em(k)
        return None

    corpo = []
    for par in paras:
        if MARCA_REGRA in par.texto:
            break
        corpo.append(par)

    # título: 1º parágrafo com texto; vale o trecho mais longo
    for i, par in enumerate(corpo):
        if par.texto.strip():
            run = max((r for r in par.runs if r[0].strip()), key=lambda r: len(r[0].strip()))
            perfil['fonte'] = fontes.get(run[3], perfil['fonte'])
            perfil['titulo'] = {'tamanho': pt(run[2]), 'negrito': run[1]}
            achou.add('titulo')
            corpo = corpo[i + 1:]
            break

    # Data Coleta / Material / Método
    hc = perfil['cabecalho']
    achados = []
    for i, par in enumerate(corpo):
        for campo, padrao in (('coleta', P_COLETA), ('material', P_MATERIAL), ('metodo', P_METODO)):
            for mm in padrao.finditer(par.texto):
                var_ini = par.texto.index('[', mm.start())
                achados.append((i, mm.start(), campo, par, mm.start(), var_ini))
    if achados:
        achados.sort(key=lambda a: (a[0], a[1]))
        ordem = []
        for _, _, campo, par, ini, var_ini in achados:
            if campo in ordem:
                continue
            ordem.append(campo)
            rot = re.sub(r'\s+', ' ', par.texto[ini:var_ini]).strip()
            if rot:
                if not rot.endswith(':'):
                    rot += ':'
                hc['rotulos'][campo] = rot
                hc['rotulo_negrito'] = primeiro_visivel(par, ini, var_ini)[1]
            var = par.formato_em(var_ini)
            hc['valor_negrito'] = var[1]
            hc['tamanho'] = pt(var[2])
        hc['ordem'] = ordem + [c for c in ('coleta', 'material', 'metodo') if c not in ordem]
        if not any(par.texto[ini:var_ini].strip() for _, _, _, par, ini, var_ini in achados):
            hc['rotulo_negrito'] = hc['valor_negrito']
        achou.add('cabecalho')

    # linha de resultado: 1º Rxxx "puro" (não _RA_, _DESCRICAO etc.)
    for par in corpo:
        txt = par.texto
        if P_COLETA.search(txt) or P_MATERIAL.search(txt) or P_METODO.search(txt):
            continue
        mm = P_R.search(txt)
        if not mm:
            continue
        seg_ini = txt.rfind('\t', 0, mm.start()) + 1
        seg_fim = txt.find('\t', mm.end())
        seg_fim = len(txt) if seg_fim < 0 else seg_fim
        if re.fullmatch(r'\s*Material\s*\.*:?\s*', txt[seg_ini:mm.start()], re.I):
            continue
        val = par.formato_em(mm.start())
        hr = perfil['resultado']
        hr['tamanho'] = pt(val[2])
        hr['valor_negrito'] = val[1]
        rot = primeiro_visivel(par, seg_ini, mm.start())
        hr['rotulo_negrito'] = rot[1] if rot else False
        uni = primeiro_visivel(par, mm.end(), seg_fim)
        hr['unidade_negrito'] = uni[1] if uni else False
        if par.tabs:
            perfil['anteriores']['tabulacoes'] = list(par.tabs)
        achou.add('resultado')
        break

    for par in corpo:
        mm = re.search(r'R\d{3}_RA_[RD]1', par.texto)
        if mm:
            perfil['anteriores']['tamanho'] = pt(par.formato_em(mm.start())[2])
            achou.add('anteriores')
            break

    # valor de referência
    for i, par in enumerate(corpo):
        mm = P_REF.search(par.texto)
        if not mm:
            continue
        run = par.formato_em(mm.start())
        href = perfil['referencia']
        rot = re.sub(r'\s+', ' ', mm.group(0)).strip()
        href['rotulo'] = rot if rot.endswith(':') else rot + ':'
        href['rotulo_negrito'] = run[1]
        href['tamanho'] = pt(run[2])
        href['posicao'] = 'ao_lado' if P_V.search(par.texto, mm.end()) else 'abaixo'
        achou.add('referencia')
        break

    for par in corpo:
        k = par.texto.find('[OBSERVACAO]')
        if k >= 0:
            perfil['observacao']['tamanho'] = pt(par.formato_em(k)[2])
            achou.add('observacao')
            break
    else:
        perfil['observacao']['tamanho'] = perfil['referencia']['tamanho']

    brancos = Counter(par.fim[0] for par in corpo if not par.texto.strip())
    if brancos:
        perfil['linha_em_branco'] = pt(brancos.most_common(1)[0][0])
        achou.add('linha_em_branco')

    faltou = [k for k in ('titulo', 'cabecalho', 'resultado', 'anteriores', 'referencia',
                          'observacao', 'linha_em_branco') if k not in achou]
    avisos = [f'"{k}" não aparece no modelo: ficou o valor padrão' for k in faltou]
    return perfil, avisos


def grava_perfil(perfil, arq):
    Path(arq).parent.mkdir(parents=True, exist_ok=True)
    Path(arq).write_text(json.dumps(perfil, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


# =================================================== laudo de amostra
AMOSTRA = {
    'titulo': 'GLICOSE', 'coleta': True, 'material': True, 'metodo': True,
    'ra_cab': ('P1',), 'obs': True, 'regra': [],
    'itens': [('res', 'R001', 'Glicose', 'mg/dL'), ('ref',), ('v', 'V001')],
    'ra_val': {'R001': ['R001_RA_R1', 'R001_RA_R2', 'R001_RA_R3']},
    'ra_dat': {'R001': ('P2', ['R001_RA_D1', 'R001_RA_D2', 'R001_RA_D3'])},
}
VALORES_AMOSTRA = [
    (r'\{$P1\}[', ''), (r']\f0\par', r'\f0\par'),
    (r'\{$P2\}[R001_RA_D1]', ' 10/10/2026'), (r'\{%\}', ''),
    ('R001_RA_R1', '88'), ('R001_RA_R2', '95'), ('R001_RA_R3', '90'),
    ('R001_RA_D2', '05/06/2026'), ('R001_RA_D3', '12/01/2026'),
    ('[DATACOLETA]', '11/12/2026'), ('[MATERIAL]', 'Soro'),
    ('[METODO]', r"Enzim\'e1tico colorim\'e9trico"),
    (' R001', ' 92'), ('V001', 'Normal: 70 a 99 mg/dL'), ('[OBSERVACAO]', ''),
]


def amostra(perfil):
    rtf = monta(copy.deepcopy(AMOSTRA), perfil)
    for de, para in VALORES_AMOSTRA:
        rtf = rtf.replace(de, para)
    return rtf


# ================================================================ execução
def sql_literal(s):
    return "N'" + str(s).replace("'", "''") + "'"


def rotulo(chave):
    """chave = nome do arquivo (modo pasta) ou (EXAME, ID_TIPO, COLUNA)."""
    if isinstance(chave, tuple):
        return f'EXAME={chave[0]} ID_TIPO={chave[1]} {chave[2]}'
    return str(chave)


def nome_arquivo(chave):
    if isinstance(chave, tuple):
        chave = '_'.join(str(c) for c in chave)
    return re.sub(r'[^\w.-]', '_', str(chave))


MOTIVO_MICRO = re.compile(
    r'antibiograma|cultura|microsc[óo]pico|parasitol|protozo|bacteri|fungo|urina rotina|'
    r'exame f[íi]sico|sedimento|espermograma|hemograma|eritrograma|leucograma', re.I)
MOTIVO_FIXO = re.compile(
    r'inferior\s+[aà]|superior\s+[aà]|n[ãa]o\s+detect|negativ|n[ãa]o\s+houve\s+crescimento|'
    r'n[ãa]o\s+reagente|reagente|aus[eê]ncia|ausente|positiv', re.I)
MOTIVO_NOTA = re.compile(r'\bnota\b|\bobs\b|observa[çc][ãa]o:|aten[çc][ãa]o', re.I)


def motivo_simples(rtf):
    """Motivo em linguagem simples (para o cliente) de um laudo não padronizado."""
    linhas = [p.texto.strip() for p in le_rtf(rtf) if p.texto.strip()]
    corpo = '\n'.join(linhas[1:])
    n = len(set(P_R.findall(corpo.split('//COMENTARIO')[0])))
    if MOTIVO_MICRO.search('\n'.join(linhas)):
        return 'Laudo de formato próprio (urina, hemograma, microbiologia etc.)'
    if n == 0:
        return 'Sem campo de resultado: laudo todo em texto fixo'
    if MOTIVO_FIXO.search(corpo):
        return 'Resultado escrito em texto fixo (ex.: "Inferior a", "Não detectável")'
    if n >= 2:
        return 'Vários resultados em formato de lista ou tabela'
    if MOTIVO_NOTA.search(corpo):
        return 'Texto fixo (nota/observação) no meio do laudo'
    return 'Estrutura diferente do padrão'


def classifica(rtf, perfil):
    """-> (situação, novo_rtf, motivo). situação: alterar | ja_padrao | vazio | revisar."""
    if not rtf or not rtf.lstrip().startswith('{\\rtf'):
        return 'revisar', None, 'não é RTF / vazio'
    try:
        novo = padroniza(rtf, perfil)
    except NaoReconhecido as e:
        if str(e) == 'laudo vazio':             # layout sem texto: nada a fazer
            return 'vazio', None, None
        return 'revisar', None, str(e)
    if novo is None:
        return 'ja_padrao', None, None
    return 'alterar', novo, None


def processa(modelos, perfil):
    """modelos: [(chave, rtf)] -> {'alterar': [(chave, antigo, novo)],
    'revisar': [(chave, motivo_tecnico, motivo_simples)], 'ja_padrao': n, 'vazios': n}"""
    out = {'alterar': [], 'revisar': [], 'ja_padrao': 0, 'vazios': 0}
    for chave, rtf in modelos:
        situacao, novo, motivo = classifica(rtf, perfil)
        if situacao == 'alterar':
            out['alterar'].append((chave, rtf, novo))
        elif situacao == 'revisar':
            out['revisar'].append((chave, motivo, motivo_simples(rtf or '')))
        elif situacao == 'ja_padrao':
            out['ja_padrao'] += 1
        else:
            out['vazios'] += 1
    return out


def cores_do_rtf(rtf):
    """Índice \\cfN -> '#rrggbb' (0 = automático, preto)."""
    m = re.search(r'\{\\colortbl\s*(.*?)\}', rtf, re.S)
    cores = ['#000000']
    if m:
        for entrada in m.group(1).split(';')[1:]:
            rgb = [re.search(rf'\\{c}(\d+)', entrada) for c in ('red', 'green', 'blue')]
            cores.append('#%02x%02x%02x' % tuple(int(x.group(1)) % 256 if x else 0 for x in rgb))
    return cores


def paras_json(rtf):
    """Parágrafos do RTF prontos para a prévia no navegador."""
    fontes, cores = fontes_do_rtf(rtf), cores_do_rtf(rtf)
    out = []
    for p in le_rtf(rtf):
        out.append({
            'tabs': list(p.tabs),
            'runs': [[t, b, fs_, fontes.get(f, 'Times New Roman'),
                      cores[cf] if 0 <= cf < len(cores) else '#000000']
                     for t, b, fs_, f, cf in p.runs],
            'fim': p.fim[0],
        })
    return out


def scripts_sql(alterar, cliente, perfil, data=None):
    """-> {nome_arquivo: texto} com os scripts BACKUP, APLICAR e DESFAZER."""
    data = data or datetime.now()
    tabela_bkp = f'MODELO_LAUDO_BKP_{data:%Y%m%d}'
    out = {f'padroniza_{cliente}_BACKUP.sql': CRLF.join([
        f'-- Backup antes da padronização de laudos {cliente} - {data:%d/%m/%Y %H:%M}',
        f"IF OBJECT_ID('{tabela_bkp}') IS NULL",
        'BEGIN',
        f'    SELECT * INTO {tabela_bkp} FROM MODELO_LAUDO;',
        'END',
        'ELSE',
        "    PRINT 'Backup já existe: " + tabela_bkp + "';",
        f'SELECT COUNT(*) AS LINHAS_NO_BACKUP FROM {tabela_bkp};', ''])}
    for sufixo, idx in (('APLICAR', 2), ('DESFAZER', 1)):
        linhas = [f'-- Padronização de laudos {cliente} - perfil "{perfil["nome"]}" - {data:%d/%m/%Y %H:%M}',
                  f'-- {len(alterar)} layout(s)', 'SET XACT_ABORT ON;', 'BEGIN TRAN;']
        for (exame, id_tipo, col), antigo, novo in alterar:
            valor = novo if idx == 2 else antigo
            linhas.append(f'UPDATE MODELO_LAUDO SET {col} = {sql_literal(valor)} '
                          f'WHERE EXAME = {sql_literal(exame)} AND ID_TIPO = {int(id_tipo)};')
        linhas += ['COMMIT;', '']
        out[f'padroniza_{cliente}_{sufixo}.sql'] = CRLF.join(linhas)
    return out


def analisa(modelos, perfil, pasta_previa, verboso=True):
    """Modo linha de comando: processa e grava as prévias. -> alterar"""
    shutil.rmtree(pasta_previa, ignore_errors=True)
    pasta_previa.mkdir(parents=True)
    r = processa(modelos, perfil)
    alterar, revisar, ok, vazios = r['alterar'], r['revisar'], r['ja_padrao'], r['vazios']
    for chave, rtf, novo in alterar:
        base = nome_arquivo(chave)
        (pasta_previa / f'{base}_antes.rtf').write_text(rtf, encoding=ENCODING, errors='replace', newline='')
        (pasta_previa / f'{base}_depois.rtf').write_text(novo, encoding=ENCODING, newline='')

    with open(pasta_previa / 'revisar_manual.txt', 'w', encoding='utf-8') as f:
        for chave, motivo, simples in revisar:
            f.write(f'{rotulo(chave)}\t{simples}\t{motivo}\n')

    if verboso:
        for chave, _, _ in alterar:
            print(f'  ALTERAR  {rotulo(chave)}')
        for chave, motivo, _ in revisar:
            print(f'  REVISAR  {rotulo(chave)}: {motivo}')
    print(f'\n{len(modelos)} modelo(s): {len(alterar)} a padronizar, '
          f'{ok} já no padrão, {vazios} vazios, {len(revisar)} para revisão manual.')
    print(f'Prévias (antes/depois) e lista de revisão em: {pasta_previa.resolve()}')
    return alterar


class XmlInvalido(ValueError):
    pass


def le_xml_texto(bruto):
    """Lê o export FOR XML PATH('m') do SSMS: [((EXAME, ID_TIPO, COLUNA), rtf)].
    Colunas NULL não vêm no XML e são ignoradas."""
    import xml.etree.ElementTree as ET
    bruto = bruto.lstrip('﻿').strip()
    if '<!DOCTYPE' in bruto[:2000].upper() or '<!ENTITY' in bruto.upper():
        raise XmlInvalido('O XML não pode ter DOCTYPE/ENTITY.')
    # o RichEdit grava um \0 no fim do RTF; o SSMS exporta como &#x0; (XML inválido)
    bruto = re.sub(r'&#(?:x0*(?:[0-8bBcCeEfF]|1[0-9a-fA-F])|0*(?:[0-8]|1[124-9]|2[0-9]|3[01]));', '', bruto)
    if not bruto.startswith('<modelos'):
        bruto = '<modelos>' + bruto + '</modelos>'
    try:
        raiz = ET.fromstring(bruto)
    except ET.ParseError as e:
        raise XmlInvalido(f'XML inválido ({e}). Confira se exportou com XML data = Unlimited.')
    modelos = []
    for m in raiz:
        chave = tuple((m.findtext(c) or '').strip() for c in CHAVES)
        if not chave[0] or not re.fullmatch(r'-?\d+', chave[1]):
            raise XmlInvalido('O XML não tem as colunas EXAME e ID_TIPO. Use a consulta do passo a passo.')
        for col in COLUNAS_LAYOUT:
            layout = m.findtext(col)
            if layout and layout.strip():
                layout = layout.replace('\r\n', '\n').replace('\n', CRLF)
                modelos.append((chave + (col,), layout))
    return modelos


def le_xml(arq):
    return le_xml_texto(Path(arq).read_text(encoding='utf-8-sig', errors='replace'))


def grava_scripts_sql(alterar, cliente, perfil):
    arquivos = scripts_sql(alterar, cliente, perfil)
    for nome, texto in arquivos.items():
        # UTF-8 com BOM: o SSMS abre certo e os N'...' mantêm os acentos
        Path(nome).write_text(texto, encoding='utf-8-sig', newline='')
    print('Scripts para rodar no SSMS do cliente (nessa ordem: BACKUP, APLICAR):')
    for nome in arquivos:
        print(f'  {Path(nome).resolve()}')


def arg(nome, obrigatorio=True):
    if nome in sys.argv and sys.argv.index(nome) + 1 < len(sys.argv):
        return sys.argv[sys.argv.index(nome) + 1]
    if obrigatorio:
        sys.exit(f'Falta o parâmetro {nome}. Rode sem parâmetros para ver a ajuda.')
    return None


def main():
    if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')

    if '--extrair-perfil' in sys.argv:
        if '--rtf' in sys.argv:
            arq = arg('--rtf')
            rtf = Path(arq).read_text(encoding=ENCODING, errors='replace')
            nome = Path(arq).stem
        else:
            exame = arg('--exame')
            achados = [r for (e, _, col), r in le_xml(arg('--xml'))
                       if e.upper() == exame.upper() and col == 'LAYOUT']
            if not achados:
                sys.exit(f'Exame {exame} não encontrado (coluna LAYOUT) no XML.')
            rtf, nome = achados[0], exame
        try:
            interpreta(le_rtf(rtf))
        except NaoReconhecido as e:
            print(f'Atenção: o modelo tem partes fora do formato reconhecido ({e}).')
        perfil, avisos = extrai_perfil(rtf, nome)
        valida_perfil(perfil)
        saida = arg('--saida', False) or f'perfis/{nome_arquivo(nome).lower()}.json'
        grava_perfil(perfil, saida)
        print(json.dumps(perfil, ensure_ascii=False, indent=2))
        for a in avisos:
            print('Aviso:', a)
        print(f'Perfil salvo em {Path(saida).resolve()}')
        return

    if '--perfil' not in sys.argv:
        print(__doc__)
        return
    perfil = carrega_perfil(arg('--perfil'))

    if '--amostra' in sys.argv:
        saida = Path(arg('--saida', False) or f'amostra_{nome_arquivo(Path(arg("--perfil")).stem)}.rtf')
        saida.write_text(amostra(perfil), encoding=ENCODING, newline='')
        print(f'Laudo de amostra salvo em {saida.resolve()}')
        return

    if '--xml' in sys.argv:
        cliente = nome_arquivo(arg('--cliente')).upper()
        modelos = le_xml(arg('--xml'))
        alterar = analisa(modelos, perfil, Path(f'previa_{cliente}'), verboso='-v' in sys.argv)
        if alterar:
            grava_scripts_sql(alterar, cliente, perfil)
        return

    if '--pasta' in sys.argv:
        pasta = Path(arg('--pasta'))
        modelos = [(a.name, a.read_text(encoding=ENCODING, errors='replace'))
                   for a in sorted(pasta.glob('*.rtf'))]
        alterar = analisa(modelos, perfil, pasta / 'previa_padronizacao')
        if not alterar or '--aplicar' not in sys.argv:
            if alterar:
                print('Simulação. Rode com --aplicar para gravar.')
            return
        for nome, _, novo in alterar:
            a = pasta / nome
            shutil.copy2(a, a.with_suffix('.bak'))
            a.write_text(novo, encoding=ENCODING, newline='')
        print('Gravado. Originais salvos como .bak na mesma pasta.')
        return

    print(__doc__)


if __name__ == '__main__':
    main()

"""
Tela "Padronizar laudos" — usa o motor padroniza_laudos.py pelo navegador.

Fluxo: o analista envia o XML exportado do MODELO_LAUDO do cliente (cria uma
sessão em memória), monta o perfil de padrão (pronto, copiado de um exame do
cliente, de um .rtf ou editado no formulário), vê a prévia e baixa um .zip com
os scripts BACKUP / APLICAR / DESFAZER, a lista de revisão manual e as prévias.

Nada é gravado em banco: as sessões ficam na memória do processo por algumas
horas (o backend roda com um único worker). Só a equipe interna (login SSO de
domínio da casa) usa esta tela; clientes e anônimos recebem 403.

O módulo não importa nada de main.py: main chama build_router(current_user=...).
"""
import io
import json
import re
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

import padroniza_laudos as pl

PASTA_PERFIS = Path(__file__).with_name('perfis_laudo')
SESSAO_TTL_S = 4 * 3600
MAX_SESSOES = 30
MAX_XML_MB = 40
MAX_RTF_KB = 512

_sessoes: dict = {}
_lock = threading.Lock()


def _limpa_sessoes():
    agora = time.time()
    with _lock:
        for sid in [s for s, v in _sessoes.items() if agora - v['usado'] > SESSAO_TTL_S]:
            del _sessoes[sid]
        while len(_sessoes) >= MAX_SESSOES:
            del _sessoes[min(_sessoes, key=lambda s: _sessoes[s]['usado'])]


def _nome_cliente(nome: str) -> str:
    nome = re.sub(r'[^\w-]', '_', (nome or '').strip(), flags=re.A).strip('_').upper()
    return nome[:40] or 'CLIENTE'


def _perfil(d) -> dict:
    try:
        return pl.perfil_de_dict(d)
    except ValueError as e:
        raise HTTPException(422, str(e))


def _chave_json(chave):
    exame, id_tipo, col = chave
    return {'exame': exame, 'id_tipo': int(id_tipo), 'coluna': col}


async def _le_upload(upload: UploadFile, limite: int) -> bytes:
    dados = await upload.read(limite + 1)
    if len(dados) > limite:
        raise HTTPException(413, f'Arquivo maior que {limite // 1024 // 1024 or 1} MB')
    return dados


def _decodifica(dados: bytes) -> str:
    for enc in ('utf-8-sig', 'utf-16'):
        try:
            return dados.decode(enc)
        except UnicodeDecodeError:
            pass
    return dados.decode('cp1252', errors='replace')


def build_router(*, current_user: Callable) -> APIRouter:
    router = APIRouter(prefix='/api/laudos')

    async def require_interno(user: dict = Depends(current_user)) -> dict:
        if user.get('anonymous') or user.get('is_client'):
            raise HTTPException(403, 'Disponível só para a equipe WMI')
        return user

    def _sessao(sid: str, user: dict) -> dict:
        with _lock:
            s = _sessoes.get(sid)
            if not s or s['dono'] != user['email']:
                raise HTTPException(404, 'Sessão não encontrada ou expirada. Envie o XML de novo.')
            s['usado'] = time.time()
            return s

    @router.get('/perfis')
    async def perfis(user: dict = Depends(require_interno)):
        out = []
        for arq in sorted(PASTA_PERFIS.glob('*.json')):
            try:
                p = pl.carrega_perfil(arq)
            except ValueError:
                continue
            out.append({'id': arq.stem, 'nome': p['nome'], 'perfil': p})
        return {'padrao': pl.PERFIL_PADRAO, 'perfis': out}

    @router.post('/sessoes')
    async def cria_sessao(xml: UploadFile = File(...), cliente: str = Form(''),
                          user: dict = Depends(require_interno)):
        dados = await _le_upload(xml, MAX_XML_MB * 1024 * 1024)
        try:
            modelos = await run_in_threadpool(pl.le_xml_texto, _decodifica(dados))
        except pl.XmlInvalido as e:
            raise HTTPException(422, str(e))
        if not modelos:
            raise HTTPException(422, 'Nenhum layout encontrado no XML.')
        _limpa_sessoes()
        sid = uuid.uuid4().hex
        nome = _nome_cliente(cliente)
        exames = sorted({c[0] for c, _ in modelos}, key=str.upper)
        with _lock:
            _sessoes[sid] = {'dono': user['email'], 'usado': time.time(), 'cliente': nome,
                             'modelos': modelos, 'resultado': None}
        return {'id': sid, 'cliente': nome, 'layouts': len(modelos), 'exames': exames}

    @router.post('/sessoes/{sid}/perfil-do-exame')
    async def perfil_do_exame(sid: str, body: dict = Body(...), user: dict = Depends(require_interno)):
        s = _sessao(sid, user)
        exame = str(body.get('exame') or '').strip().upper()
        layouts = [(c, r) for c, r in s['modelos'] if c[0].upper() == exame]
        principal = [r for c, r in layouts if c[2] == 'LAYOUT'] or [r for _, r in layouts]
        if not principal:
            raise HTTPException(404, f'Exame {exame} não encontrado no XML.')
        return await run_in_threadpool(_extrai, principal[0], exame)

    @router.post('/perfil-do-rtf')
    async def perfil_do_rtf(rtf: UploadFile = File(...), user: dict = Depends(require_interno)):
        dados = await _le_upload(rtf, MAX_RTF_KB * 1024)
        texto = dados.decode('cp1252', errors='replace')
        if not texto.lstrip().startswith('{\\rtf'):
            raise HTTPException(422, 'O arquivo não é um RTF.')
        return await run_in_threadpool(_extrai, texto, Path(rtf.filename or 'modelo').stem[:40])

    def _extrai(rtf: str, nome: str) -> dict:
        perfil, avisos = pl.extrai_perfil(rtf, nome)
        try:
            pl.interpreta(pl.le_rtf(rtf))
        except pl.NaoReconhecido as e:
            avisos.insert(0, f'O modelo tem partes fora do formato reconhecido ({e}); confira o perfil.')
        try:
            pl.valida_perfil(perfil)
        except ValueError as e:
            raise HTTPException(422, f'Não deu para extrair um perfil válido deste modelo. {e}')
        return {'perfil': perfil, 'avisos': avisos}

    @router.post('/amostra')
    async def amostra(body: dict = Body(...), user: dict = Depends(require_interno)):
        perfil = _perfil(body.get('perfil'))
        return {'paras': pl.paras_json(pl.amostra(perfil))}

    @router.post('/sessoes/{sid}/previa')
    async def previa(sid: str, body: dict = Body(...), user: dict = Depends(require_interno)):
        s = _sessao(sid, user)
        perfil = _perfil(body.get('perfil'))
        exame = str(body.get('exame') or '').strip().upper()
        layouts = [(c, r) for c, r in s['modelos'] if c[0].upper() == exame]
        if not layouts:
            raise HTTPException(404, f'Exame {exame} não encontrado no XML.')

        def calcula():
            out = []
            for chave, rtf in layouts:
                situacao, novo, motivo = pl.classifica(rtf, perfil)
                if situacao == 'vazio':
                    continue
                out.append({**_chave_json(chave), 'situacao': situacao, 'motivo': motivo,
                            'motivo_simples': pl.motivo_simples(rtf) if situacao == 'revisar' else None,
                            'antes': pl.paras_json(rtf),
                            'depois': pl.paras_json(novo) if novo else None})
            return out
        return {'exame': exame, 'layouts': await run_in_threadpool(calcula)}

    @router.post('/sessoes/{sid}/analisar')
    async def analisar(sid: str, body: dict = Body(...), user: dict = Depends(require_interno)):
        s = _sessao(sid, user)
        perfil = _perfil(body.get('perfil'))
        r = await run_in_threadpool(pl.processa, s['modelos'], perfil)
        r['perfil'], r['quando'] = perfil, datetime.now()
        s['resultado'] = r
        return {
            'cliente': s['cliente'], 'layouts': len(s['modelos']),
            'alterar': [_chave_json(c) for c, _, _ in r['alterar']],
            'revisar': [{**_chave_json(c), 'motivo': m, 'motivo_simples': ms} for c, m, ms in r['revisar']],
            'ja_padrao': r['ja_padrao'], 'vazios': r['vazios'],
        }

    @router.get('/sessoes/{sid}/pacote')
    async def pacote(sid: str, user: dict = Depends(require_interno)):
        s = _sessao(sid, user)
        r = s['resultado']
        if not r:
            raise HTTPException(409, 'Rode a análise antes de baixar o pacote.')
        cliente = s['cliente']

        def monta_zip() -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
                for nome, texto in pl.scripts_sql(r['alterar'], cliente, r['perfil'], r['quando']).items():
                    z.writestr(nome, texto.encode('utf-8-sig'))   # BOM: o SSMS mantém os acentos
                linhas = ['EXAME;ID_TIPO;LAYOUT;MOTIVO;DETALHE']
                for (e, t, c), m, ms in r['revisar']:
                    linhas.append(';'.join(x.replace(';', ',') for x in (e, str(t), c, ms, m)))
                z.writestr(f'{cliente}_revisar_manual.csv', ('\r\n'.join(linhas) + '\r\n').encode('utf-8-sig'))
                z.writestr(f'{cliente}_perfil.json', json.dumps(r['perfil'], ensure_ascii=False, indent=2))
                for chave, antes, depois in r['alterar']:
                    base = pl.nome_arquivo(chave)
                    z.writestr(f'previa/{base}_antes.rtf', antes.encode(pl.ENCODING, errors='replace'))
                    z.writestr(f'previa/{base}_depois.rtf', depois.encode(pl.ENCODING, errors='replace'))
                z.writestr('LEIA-ME.txt', LEIA_ME.format(cliente=cliente, n=len(r['alterar'])).encode('utf-8-sig'))
            return buf.getvalue()

        dados = await run_in_threadpool(monta_zip)
        nome = f'padronizacao_laudos_{cliente}_{r["quando"]:%Y%m%d_%H%M}.zip'
        return Response(dados, media_type='application/zip',
                        headers={'Content-Disposition': f'attachment; filename="{nome}"'})

    return router


LEIA_ME = """Padronização de laudos - {cliente}

{n} layout(s) serão alterados.

No SSMS do cliente, nesta ordem:
  1. padroniza_{cliente}_BACKUP.sql   (copia a MODELO_LAUDO para MODELO_LAUDO_BKP_<data>)
  2. padroniza_{cliente}_APLICAR.sql  (aplica o padrão)
Para voltar atrás: padroniza_{cliente}_DESFAZER.sql

Antes de aplicar, abra algumas prévias (pasta previa, _antes.rtf e _depois.rtf)
no WordPad. Depois de aplicar, imprima alguns laudos no Autolac para conferir.

{cliente}_revisar_manual.csv: layouts que NÃO foram alterados e precisam de
ajuste manual no cadastro do modelo de laudo (abre no Excel).
"""

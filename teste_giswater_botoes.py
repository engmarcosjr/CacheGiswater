# -*- coding: utf-8 -*-
"""
Teste do Cache Local do Mapa com um projeto Giswater real e os botões reais.

Precisa de QGIS 3.x (o Giswater 3.6 não carrega no QGIS 4) e de um projeto
.qgs gerado a partir do modelo do Giswater (resources/templates/qgisproject).

    QGIS --nologo --noversioncheck --profiles-path <pasta> --code teste_giswater_botoes.py

Variáveis de ambiente:
    CACHE_PG, CACHE_ESQUEMA, CACHE_LOG_PG, CACHE_PSQL, CACHE_SAIDA
        (as mesmas de teste_giswater.py)
    CACHE_PROJETO  arquivo .qgs do Giswater

Uma janela modal (pergunta, aviso, menu) travaria o --code; um vigia fecha
essas janelas a cada segundo e registra o que fechou.

Usar só em banco descartável.
"""
import os
import subprocess
import sys
import time
import traceback

from qgis.core import QgsProject, QgsSettings, QgsVectorLayer
from qgis.PyQt.QtCore import QPoint, Qt, QTimer
from qgis.PyQt.QtTest import QTest
from qgis.PyQt.QtWidgets import QApplication, QToolBar
from qgis.utils import iface, plugins
import qgis.utils as qu

ENV = os.environ.get
PG = ENV('CACHE_PG', 'host=127.0.0.1 port=5433 dbname=gw_db user=postgres')
ESQ = ENV('CACHE_ESQUEMA', 'ws_sample')
LOG = ENV('CACHE_LOG_PG', os.path.expanduser(
    '~/.local/share/pg_gwteste/data/log/postgresql.log'))
PSQL = ENV('CACHE_PSQL', 'psql')
SAIDA = ENV('CACHE_SAIDA', os.path.dirname(os.path.abspath(__file__)))
PROJETO = ENV('CACHE_PROJETO', '')

os.makedirs(SAIDA, exist_ok=True)
out = open(os.path.join(SAIDA, 'resultado_botoes.txt'), 'w', buffering=1)
contagem = {'ok': 0, 'falha': 0}
fechadas = []


def p(*a):
    print(*a, file=out)


def ok(nome, cond, extra=''):
    contagem['ok' if cond else 'falha'] += 1
    p('OK   ' if cond else 'FALHA', nome, extra)


def sql(comando):
    r = subprocess.run([PSQL, PG, '-XAtqc', comando],
                       capture_output=True, text=True)
    return r.stdout.strip()


def espera(f, t=60):
    fim = time.time() + t
    while time.time() < fim and not f():
        QTest.qWait(50)
    return f()


def _erro_python(tipo, valor, tb, msg=None, *args, **kwargs):
    p('ERRO PYTHON', msg or '', ''.join(
        traceback.format_exception(tipo, valor, tb))[-3000:])


qu.showException = _erro_python
qu.open_stack_dialog = _erro_python
sys.excepthook = lambda t, v, tb: _erro_python(t, v, tb, 'excepthook')


def vigia():
    """Fecha menus e janelas modais que travariam o roteiro."""
    w = QApplication.activePopupWidget()
    if w is not None:
        fechadas.append('menu ' + type(w).__name__)
        w.close()
    w = QApplication.activeModalWidget()
    if w is not None:
        texto = getattr(w, 'text', lambda: '')() if hasattr(w, 'text') else ''
        fechadas.append('modal %s %r %r' % (type(w).__name__,
                                           w.windowTitle(), texto[:120]))
        if hasattr(w, 'reject'):
            w.reject()
        else:
            w.close()


timer_vigia = QTimer()
timer_vigia.setInterval(1000)
timer_vigia.timeout.connect(vigia)


def janelas_gw():
    return [w for w in QApplication.topLevelWidgets() if w.isVisible()
            and type(w).__module__.split('.')[0] == 'giswater']


def fechar_giswater():
    for w in janelas_gw():
        w.close()
    QTest.qWait(200)
    # Primeiro solta a ferramenta (Gw* ou de digitalização), depois descarta
    iface.actionPan().trigger()
    QTest.qWait(100)
    for l in QgsProject.instance().mapLayers().values():
        if isinstance(l, QgsVectorLayer) and l.isEditable():
            l.rollBack()


def barras_gw():
    return [b for b in iface.mainWindow().findChildren(QToolBar)
            if b.property('gw_name')]


def postgis_visiveis():
    c = iface.mapCanvas()
    raiz = QgsProject.instance().layerTreeRoot()
    return [n.layer() for n in raiz.findLayers()
            if n.isVisible() and n.layer() is not None
            and n.layer().providerType() == 'postgres'
            and n.layer().isSpatial()]


def pronto(P):
    return P.ativo and P.modo == 'local' and not P.fila and not P.baixando


def main():
    try:
        timer_vigia.start()
        QgsSettings().setValue('cache_local_mapa/automatico', True)
        for nome in ('giswater', 'cache_local_mapa'):
            try:
                l = qu.loadPlugin(nome)
                s = qu.startPlugin(nome) if l else None
            except Exception as ex:
                l, s = False, repr(ex)
            p('plugin', nome, l, s)
            if nome == 'giswater' and l:
                from qgis.PyQt.QtSql import QSqlDatabase
                if 'QPSQL' not in QSqlDatabase.drivers():
                    # O QGIS oficial do macOS não traz o driver QPSQL. O
                    # Giswater só o usa nas telas de tabela (QSqlTableModel);
                    # as funções do banco vão por psycopg2.
                    from giswater.libs import tools_db
                    tools_db.create_qsqldatabase_connection = \
                        lambda *a, **k: True
                    p('AVISO: sem driver QPSQL; conexão QSqlDatabase do '
                      'Giswater substituída no teste. Telas de tabela do '
                      'Giswater não foram testadas.')
                if sys.platform == 'darwin':
                    # GwTask.run (Giswater 3.6) chama QAction.setEnabled na
                    # thread da tarefa; no macOS isso derruba o QGIS. Mesma
                    # rotina, sem mexer na interface fora da thread principal.
                    from giswater.core.threads import task as gw_task
                    from giswater.libs import lib_vars, tools_db, tools_log

                    def _run(self):
                        lib_vars.session_vars['threads'].append(self)
                        self.aux_conn = tools_db.dao.get_aux_conn()
                        tools_log.log_info(
                            f"Started task {self.description()}")
                        return True

                    gw_task.GwTask.run = _run
                    p('AVISO: macOS; GwTask.run do Giswater substituída no '
                      'teste (sem setEnabled fora da thread principal).')
        P = plugins['cache_local_mapa']
        pr = QgsProject.instance()
        c = iface.mapCanvas()

        t0 = time.time()
        # Pelo mesmo caminho da interface, que emite iface.projectRead
        iface.addProject(PROJETO)
        ok('projeto Giswater aberto', len(pr.mapLayers()) > 0,
           len(pr.mapLayers()))
        ok('barras do Giswater criadas', espera(lambda: barras_gw(), 90),
           [b.property('gw_name') for b in barras_gw()])
        ok('cache ligou sozinho', espera(lambda: P.ativo, 30))
        r = P.ativo and espera(lambda: pronto(P) and P.copias, 300)
        vis = postgis_visiveis()
        p('camadas: %d no projeto, %d PostGIS visíveis, %d cópias, falhas %s'
          % (len(pr.mapLayers()), len(vis), len(P.copias), P.falhas))
        p('tempo da abertura até as cópias prontas: %.1f s' % (time.time() - t0))
        from cache_local_mapa.plugin import contar_no_banco
        for lid in list(P.falhas):
            l = pr.mapLayer(lid)
            if l is not None:
                p('diagnóstico', l.name(), 'contagem no banco:',
                  contar_no_banco(None, l.source()), 'featureCount:',
                  l.featureCount(), 'chave:', l.primaryKeyAttributes())
        ok('todas as visíveis baixadas', r and len(P.copias) + len(
            P._excluidas()) >= len(vis) - len(P.falhas), P.falhas)
        QTest.qWait(1500)

        a = os.path.getsize(LOG)
        for i in range(5):
            c.zoomByFactor(0.8 if i % 2 else 0.7)
            QTest.qWait(300)
            espera(lambda: not c.isDrawing(), 60)
        texto = open(LOG, errors='ignore').read()[a:]
        n = sum(1 for l in texto.splitlines()
                if 'DECLARE' in l and 'the_geom' in l)
        ok('zoom no projeto Giswater sem consulta espacial', n == 0, n)

        # ---------------------------------------- inventário de botões
        acoes = []
        for b in barras_gw():
            for ac in b.actions():
                if ac.objectName().startswith('Gw') and ac.isVisible():
                    acoes.append((b, ac))
        consulta = sorted({ac.objectName() for _b, ac in acoes
                           if ac.objectName() in __import__(
                               'cache_local_mapa.plugin', fromlist=['x']
                           ).GW_CONSULTA})
        banco = sorted({ac.objectName() for _b, ac in acoes} - set(consulta))
        p('botões de consulta (%d): %s' % (len(consulta), ', '.join(consulta)))
        p('botões que vão ao banco (%d): %s' % (len(banco), ', '.join(banco)))

        # --------------------------- Info com as cópias na tela
        info = [ac for _b, ac in acoes if ac.objectName() == 'GwInfoButton']
        if info:
            ac = info[0]
            b = [b for b, a in acoes if a is ac][0]
            QTest.mouseClick(b.widgetForAction(ac), Qt.MouseButton.LeftButton)
            QTest.qWait(500)
            ok('Info mantém a cópia local', P.modo == 'local'
               and any(l.providerType() == 'ogr' for l in c.layers()))
            xy = sql(f"select st_x(the_geom), st_y(the_geom) from "
                     f"{ESQ}.v_edit_node order by node_id limit 1 offset 50")
            x, y = (float(v) for v in xy.split('|'))
            c.setCenter(__import__('qgis.core', fromlist=['x']).QgsPointXY(x, y))
            c.zoomScale(500)
            espera(lambda: not c.isDrawing(), 30)
            QTest.qWait(500)
            px = c.getCoordinateTransform().transform(x, y)
            ponto = QPoint(int(px.x()), int(px.y()))
            QTest.mouseClick(c.viewport(), Qt.MouseButton.LeftButton,
                             Qt.KeyboardModifier.NoModifier, ponto)
            abriu = espera(lambda: janelas_gw(), 20)
            ok('Info abre a ficha do Giswater com a cópia na tela', abriu,
               [w.windowTitle() for w in janelas_gw()])
            ok('ficha aberta não tira do modo local', P.modo == 'local')
            fechar_giswater()

        # -------------------------- cada botão de edição real
        for nome in banco:
            b, ac = [(b, a) for b, a in acoes if a.objectName() == nome][0]
            if not ac.isEnabled():
                p('PULADO', nome, '(desabilitado)')
                continue
            fechar_giswater()
            n_vigia = len(fechadas)
            voltou = P.voltar_local()
            espera(lambda: pronto(P), 120)
            if P.modo != 'local':
                p('   diagnóstico: voltar_local=%r, em edição=%s, ferramenta=%s,'
                  ' janelas=%s, vigia=%s' % (
                      voltou, [l.name() for l in P._em_edicao()],
                      type(c.mapTool()).__name__,
                      [w.windowTitle() for w in janelas_gw()],
                      fechadas[n_vigia:]))
            w = b.widgetForAction(ac)
            antes = P.modo
            QTest.mouseClick(w, Qt.MouseButton.LeftButton)
            QTest.qWait(800)
            ok(nome + ' vai ao banco', antes == 'local' and P.modo == 'banco'
               and not any(l.providerType() == 'ogr' for l in c.layers()),
               (antes, P.modo, type(c.mapTool()).__name__,
                [x.windowTitle() for x in janelas_gw()][:2]))

        # ------------------- volta da edição: tempo e consistência
        fechar_giswater()
        t0 = time.time()
        voltou = P.voltar_local()
        r = espera(lambda: pronto(P) and P.copias, 300)
        p('tempo para voltar à cópia local: %.1f s' % (time.time() - t0))
        ok('volta para local depois dos botões', voltou and r, P.falhas)
        arc = [l for l in pr.mapLayers().values()
               if isinstance(l, QgsVectorLayer)
               and '"v_edit_arc"' in l.source()]
        if arc and arc[0].id() in P.copias:
            n_arc = int(sql(f'select count(*) from {ESQ}.v_edit_arc'))
            ok('cópia de v_edit_arc confere com o banco',
               P.copias[arc[0].id()].layer.featureCount() == n_arc,
               (P.copias[arc[0].id()].layer.featureCount(), n_arc))

        iface.mainWindow().grab().save(os.path.join(SAIDA, 'tela_botoes.png'))
        pasta = P.pasta
        pr.clear()
        QTest.qWait(2500)
        ok('limpa ao fechar', not os.path.exists(pasta) and not P.ativo)
    except Exception:
        p(traceback.format_exc())
    p('janelas fechadas pelo vigia:', len(fechadas))
    for f in fechadas:
        p('   ', f)
    p('FIM: %(ok)d OK, %(falha)d FALHA' % contagem)
    out.close()
    os._exit(0)


QTimer.singleShot(3000, main)

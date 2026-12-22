# -*- coding: utf-8 -*-
"""
Teste do Cache Local do Mapa sobre o banco de exemplo do Giswater 3.6 (ws).

Roda dentro do QGIS:
    QGIS --nologo --noversioncheck --profiles-path <pasta> --code teste_giswater.py

Configuração por variáveis de ambiente (valores padrão entre parênteses):
    CACHE_PG       conexão libpq      (host=127.0.0.1 port=5433 dbname=gw_db user=postgres)
    CACHE_ESQUEMA  esquema Giswater   (ws_sample)
    CACHE_SRID     SRID               (25831)
    CACHE_LOG_PG   log do PostgreSQL com log_statement = 'all'
    CACHE_PSQL     executável psql    (psql)
    CACHE_PLUGINS  pasta com cache_local_mapa e giswater
    CACHE_SAIDA    pasta de resultados

O roteiro altera dados e derruba conexões do banco. Usar só em banco descartável.
"""
import os
import subprocess
import sys
import time
import traceback

from qgis.core import (
    QgsCategorizedSymbolRenderer, QgsCoordinateReferenceSystem, QgsProject,
    QgsRectangle, QgsRendererCategory, QgsSymbol, QgsVectorLayer)
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtTest import QTest
from qgis.PyQt.QtWidgets import QAction, QActionGroup
from qgis.utils import iface, plugins
import qgis.utils as qu

ENV = os.environ.get
PG = ENV('CACHE_PG', 'host=127.0.0.1 port=5433 dbname=gw_db user=postgres')
ESQ = ENV('CACHE_ESQUEMA', 'ws_sample')
SRID = ENV('CACHE_SRID', '25831')
LOG = ENV('CACHE_LOG_PG', os.path.expanduser(
    '~/.local/share/pg_gwteste/data/log/postgresql.log'))
PSQL = ENV('CACHE_PSQL', 'psql')
PLUGINS = ENV('CACHE_PLUGINS', '')
SAIDA = ENV('CACHE_SAIDA', os.path.dirname(os.path.abspath(__file__)))

os.makedirs(SAIDA, exist_ok=True)
out = open(os.path.join(SAIDA, 'resultado.txt'), 'w', buffering=1)
contagem = {'ok': 0, 'falha': 0}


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


def pos():
    return os.path.getsize(LOG)


def consultas(a):
    s = open(LOG, errors='ignore').read()[a:]
    return [l for l in s.splitlines() if 'DECLARE' in l and 'the_geom' in l]


def desenha():
    c = iface.mapCanvas()
    QTest.qWait(300)
    espera(lambda: not c.isDrawing(), 60)
    QTest.qWait(150)


def zoom(n=5):
    c = iface.mapCanvas()
    for i in range(n):
        c.zoomByFactor(0.8 if i % 2 else 0.7)
        desenha()


def camada(view, chave, geom):
    uri = (f"{PG} key='{chave}' estimatedmetadata=true srid={SRID} "
           f"type={geom} checkPrimaryKeyUnicity='0' "
           f"table=\"{ESQ}\".\"{view}\" (the_geom)")
    return QgsVectorLayer(uri, view, 'postgres')


def total(view):
    return int(sql(f'select count(*) from {ESQ}.{view}'))


def _erro_python(tipo, valor, tb, msg=None, *args, **kwargs):
    """Grava no resultado o erro que o QGIS mostraria numa janela modal."""
    p('ERRO PYTHON', msg or '', ''.join(
        traceback.format_exception(tipo, valor, tb))[-4000:])


# Uma janela de erro modal trava o roteiro; o erro vai para o arquivo
qu.showException = _erro_python
qu.open_stack_dialog = _erro_python
sys.excepthook = lambda t, v, tb: _erro_python(t, v, tb, 'excepthook')


def main():
    try:
        if PLUGINS:
            sys.path.insert(0, PLUGINS)
        gw_ok = False
        for nome in ('giswater', 'cache_local_mapa'):
            try:
                l = qu.loadPlugin(nome)
                s = qu.startPlugin(nome) if l else None
            except Exception as ex:
                l, s = False, repr(ex)
            p('plugin', nome, 'carregado' if l else 'NÃO carregado', s)
            if nome == 'giswater':
                gw_ok = bool(l and s)
        P = plugins['cache_local_mapa']
        pr = QgsProject.instance()
        c = iface.mapCanvas()
        pr.setCrs(QgsCoordinateReferenceSystem('EPSG:' + SRID))

        arc = camada('v_edit_arc', 'arc_id', 'LineString')
        node = camada('v_edit_node', 'node_id', 'Point')
        ok('camadas válidas', arc.isValid() and node.isValid())
        n_arc, n_node = total('v_edit_arc'), total('v_edit_node')
        p('banco: v_edit_arc', n_arc, 'v_edit_node', n_node)

        cats = sql(f"select string_agg(distinct arccat_id, '|') "
                   f"from {ESQ}.v_edit_arc").split('|')
        sym = QgsSymbol.defaultSymbol(arc.geometryType())
        arc.setRenderer(QgsCategorizedSymbolRenderer(
            'arccat_id', [QgsRendererCategory(v, sym.clone(), v) for v in cats]))
        pr.addMapLayers([arc, node])
        ext = arc.extent()
        c.setExtent(QgsRectangle(ext.xMinimum(), ext.yMinimum(),
                                 ext.xMaximum(), ext.yMaximum()))
        desenha()

        a = pos()
        zoom()
        base = len(consultas(a))
        ok('sem plugin consulta a cada zoom', base >= 5, base)

        t0 = time.time()
        P.ativar()
        r = espera(lambda: len(P.copias) == 2)
        ok('baixou 2 camadas', r, P.falhas)
        p('tempo do primeiro download: %.2f s' % (time.time() - t0))
        desenha()
        ok('cópias fora do projeto', len(pr.mapLayers()) == 2
           and len(pr.layerTreeRoot().findLayers()) == 2)
        ok('tela usa ogr', all(l.providerType() == 'ogr' for l in c.layers()),
           [l.providerType() for l in c.layers()])
        QTest.qWait(1000)
        a = pos()
        zoom()
        n = len(consultas(a))
        ok('com cache zero consultas no zoom', n == 0, n)

        cp = P.copias[arc.id()].layer
        p('campos da cópia', cp.fields().names(), cp.featureCount())
        ok('contagem da cópia igual ao banco', cp.featureCount() == n_arc,
           (cp.featureCount(), n_arc))
        ok('simbologia igual', cp.renderer().type() == 'categorizedSymbol')
        ok('cópia recusa edição', cp.startEditing() is False)
        cp.setReadOnly(False)
        e = cp.startEditing()
        gravou = False
        if e:
            cp.deleteFeature(next(cp.getFeatures()).id())
            gravou = cp.commitChanges()
        ok('arquivo recusa gravação mesmo sem a trava do QGIS', not gravou,
           f'editou={e}')
        if cp.isEditable():
            cp.rollBack()
        cp.setReadOnly(True)

        raiz = pr.layerTreeRoot()
        raiz.findLayer(node.id()).setItemVisibilityChecked(False)
        desenha()
        ok('ocultar na árvore funciona',
           [l.name() for l in c.layers()] == ['v_edit_arc']
           and c.layers()[0].providerType() == 'ogr')
        raiz.findLayer(node.id()).setItemVisibilityChecked(True)
        desenha()

        dois = sql(f'select string_agg(quote_literal(arc_id), \',\') from '
                   f'(select arc_id from {ESQ}.v_edit_arc order by arc_id '
                   f'limit 2) x')
        arc.selectByExpression(f'arc_id in ({dois})')
        ok('seleção aparece na cópia', cp.selectedFeatureCount() == 2,
           cp.selectedFeatureCount())

        arc.setRenderer(QgsCategorizedSymbolRenderer(
            'presszone_id', [QgsRendererCategory('1', sym.clone(), '1')]))
        arc.emitStyleChanged()
        ok('estilo com coluna nova rebaixa', espera(
            lambda: arc.id() in P.copias and 'presszone_id'
            in P.copias[arc.id()].layer.fields().names()))

        qgs = os.path.join(SAIDA, 'projeto.qgs')
        pr.write(qgs)
        s = open(qgs).read()
        ok('projeto salvo sem cópia',
           '.gpkg' not in s and 'providerKey="ogr"' not in s)

        # ------------------------------------------- botões do Giswater
        if gw_ok:
            from giswater.core.toolbars.dialog import GwAction
            from giswater.core.toolbars import buttons as B
            tb = iface.addToolBar('gw')
            tb.setProperty('gw_name', 'edit')
            ag = QActionGroup(iface.mainWindow())
            visto = []

            class Falso(GwAction):
                def clicked_event(self):
                    visto.append((self.action.objectName(), P.modo))

            F = {n: Falso('', n, n, tb, ag) for n in (
                'GwSearchButton', 'GwSelectorButton', 'GwFeatureDeleteButton',
                'GwNovoQualquer')}
            P._ligar_giswater()
            F['GwSearchButton'].action.trigger()
            ok('consulta do Giswater mantém local', P.modo == 'local')
            for n in ('GwSelectorButton', 'GwFeatureDeleteButton',
                      'GwNovoQualquer'):
                espera(lambda: len(P.copias) == 2)
                QTest.mouseClick(tb.widgetForAction(F[n].action),
                                 Qt.MouseButton.LeftButton)
                ok(n + ' vai ao banco antes do Giswater',
                   visto and visto[-1] == (n, 'banco') and all(
                       l.providerType() == 'postgres' for l in c.layers()),
                   visto[-1:])
                P.voltar_local()
            ok('volta e baixa de novo', espera(lambda: len(P.copias) == 2))
            try:
                mt = B.GwArcDivideButton('', 'GwArcDivideButton', 'x',
                                         None, None)
            except Exception as ex:
                p('maptool real não instanciou:', repr(ex))
                mt = None
            if mt:
                mt.action = QAction('x')
                c.setMapTool(mt)
                ok('maptool real vai ao banco', P.modo == 'banco')
                iface.actionPan().trigger()
                P.voltar_local()
                espera(lambda: len(P.copias) == 2)
        else:
            p('PULADO: testes dos botões do Giswater (plugin não carregou)')

        # ------------------------------------------ edição de verdade
        arc.startEditing()
        ok('lápis vai ao banco', P.modo == 'banco' and not P.copias
           and c.layers()[0].providerType() == 'postgres')
        f = next(arc.getFeatures())
        arc.changeAttributeValue(f.id(), arc.fields().indexOf('observ'),
                                 'teste cache local')
        ok('bloqueia volta com edição aberta', P.voltar_local() is False)
        salvou = arc.commitChanges()
        ok('grava no banco pela view do Giswater', salvou, arc.commitErrors())
        if not salvou:
            arc.rollBack()
        lido = sql(f"select observ from {ESQ}.v_edit_arc "
                   f"where arc_id = '{f['arc_id']}'")
        ok('valor gravado chegou ao banco', lido == 'teste cache local', lido)
        ok('volta depois de salvar', P.voltar_local())
        espera(lambda: len(P.copias) == 2)
        cp = P.copias[arc.id()].layer
        ok('cópia nova tem a contagem do banco',
           cp.featureCount() == total('v_edit_arc'), cp.featureCount())

        # ----------------------------- edição iniciada durante download
        P.atualizar()
        node.startEditing()
        QTest.qWait(1500)
        ok('download em curso não volta após editar',
           P.modo == 'banco' and not P.copias and not P.baixando)
        node.rollBack()
        P.voltar_local()
        espera(lambda: len(P.copias) == 2)

        # ------------------------------------------------------- filtro
        cat = cats[0]
        n_cat = int(sql(f"select count(*) from {ESQ}.v_edit_arc "
                        f"where arccat_id = '{cat}'"))
        arc.setSubsetString(f"arccat_id = '{cat}'")
        ok('filtro rebaixa', espera(
            lambda: arc.id() in P.copias and not P.baixando
            and P.copias[arc.id()].layer.featureCount() == n_cat),
           n_cat)
        arc.setSubsetString('')
        espera(lambda: not P.baixando and len(P.copias) == 2)

        # ------------------- filtro trocado com o download em curso
        P.atualizar()
        em_curso = arc.id() in P.baixando
        ok('download em curso antes do filtro', em_curso)
        arc.setSubsetString(f"arccat_id = '{cat}'")
        r = espera(lambda: not P.baixando and arc.id() in P.copias
                   and P.copias[arc.id()].layer.featureCount() == n_cat)
        ok('filtro durante download instala a cópia filtrada',
           r and arc.id() not in P.falhas,
           (P.falhas, P.copias[arc.id()].layer.featureCount()
            if arc.id() in P.copias else None))
        arc.setSubsetString('')
        espera(lambda: not P.baixando and len(P.copias) == 2
               and P.copias[arc.id()].layer.featureCount() == n_arc)

        # ------------------------------------------- queda de conexão
        P.atualizar()
        derrubar = (f"select pg_terminate_backend(pid) from pg_stat_activity "
                    f"where pid <> pg_backend_pid() and datname = "
                    f"current_database()")
        for _ in range(200):
            QTest.qWait(3)
            sql(derrubar)
            if not P.baixando:
                break
        espera(lambda: not P.baixando)
        p('queda: falhas', P.falhas,
          {k[:14]: v.layer.featureCount() for k, v in P.copias.items()})
        esperado = {arc.id(): total('v_edit_arc'), node.id(): n_node}
        ok('nenhuma cópia incompleta', all(
            v.layer.featureCount() == esperado[k]
            for k, v in P.copias.items()))

        # ---------- filtro trocado com a tarefa antiga JÁ gravando
        # Precisa de uma view lenta (ver CACHE_VIEW_LENTA); com a rede
        # pequena o download termina antes de dar tempo de trocar o filtro.
        lenta_view = ENV('CACHE_VIEW_LENTA', 'v_teste_arc_lento')
        if sql(f"select to_regclass('{ESQ}.{lenta_view}')"):
            from qgis.core import QgsTask
            lenta = camada(lenta_view, 'arc_id', 'LineString')
            pr.addMapLayer(lenta)
            espera(lambda: lenta.id() in P.copias, 120)
            P.atualizar()
            tarefa = P.baixando.get(lenta.id(), (None, None))[1]
            rodando = espera(lambda: tarefa is not None
                             and tarefa.status() == QgsTask.Running, 30)
            ok('tarefa antiga em execução antes do filtro', rodando)
            arc_cat = cats[0]
            lenta.setSubsetString(f"arccat_id = '{arc_cat}'")
            r = espera(lambda: lenta.id() not in P.baixando
                       and lenta.id() in P.copias, 120)
            QTest.qWait(1500)
            n_lenta = P.copias[lenta.id()].layer.featureCount() \
                if lenta.id() in P.copias else None
            ok('filtro com tarefa em execução instala a cópia filtrada',
               r and n_lenta == n_cat and lenta.id() not in P.falhas,
               (n_lenta, n_cat, P.falhas.get(lenta.id())))
            pr.removeMapLayer(lenta.id())
        else:
            p('PULADO: view lenta', lenta_view, 'não existe')

        QTest.qWait(500)
        iface.mainWindow().grab().save(os.path.join(SAIDA, 'tela.png'))
        pasta = P.pasta
        pr.clear()
        QTest.qWait(2500)
        ok('limpa ao fechar', not os.path.exists(pasta) and not P.ativo)
        qu.unloadPlugin('cache_local_mapa')
        ok('descarrega', True)
    except Exception:
        p(traceback.format_exc())
    p('FIM: %(ok)d OK, %(falha)d FALHA' % contagem)
    out.close()
    os._exit(0)


QTimer.singleShot(3000, main)

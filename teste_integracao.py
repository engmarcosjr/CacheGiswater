import os,sys,time,traceback,glob
from qgis.core import *; from qgis.utils import iface,plugins; import qgis.utils as qu
from qgis.PyQt.QtCore import *; from qgis.PyQt.QtWidgets import *; from qgis.PyQt.QtTest import QTest
LOG='/var/log/postgresql/postgresql-16-main.log'; out=open('/home/teste/out.txt','w',buffering=1)
def p(*a): print(*a,file=out)
def ok(n,c,x=''): p(('OK   ' if c else 'FALHA'),n,x)
def espera(f,t=60):
    e=time.time()+t
    while time.time()<e and not f(): QTest.qWait(50)
    return f()
def pos(): return os.path.getsize(LOG)
def consultas(a):
    s=open(LOG,errors='ignore').read()[a:]; return [l for l in s.splitlines() if 'DECLARE' in l and 'the_geom' in l]
def desenha():
    c=iface.mapCanvas(); QTest.qWait(300); espera(lambda: not c.isDrawing(),60); QTest.qWait(150)
def zoom(n=5):
    c=iface.mapCanvas()
    for i in range(n): c.zoomByFactor(0.8 if i%2 else 0.7); desenha()
def main():
  try:
    sys.path.insert(0,'/home/teste/.local/share/QGIS/QGIS3/profiles/default/python/plugins')
    for n in ('giswater','cache_local_mapa'):
        l=qu.loadPlugin(n); s=qu.startPlugin(n) if l else None; p('plugin',n,l,s)
    P=plugins['cache_local_mapa']; pr=QgsProject.instance(); c=iface.mapCanvas(); pr.setCrs(QgsCoordinateReferenceSystem('EPSG:31982'))
    def pg(t,k,g):
        return QgsVectorLayer(f"dbname='redes' host=127.0.0.1 port=5432 user='teste' password='x' key='{k}' estimatedmetadata=true srid=31982 type={g} table=\"ws\".\"{t}\" (the_geom)",t,'postgres')
    arc,node=pg('v_edit_arc','arc_id','LineString'),pg('v_edit_node','node_id','Point')
    ok('camadas validas',arc.isValid() and node.isValid())
    arc.setRenderer(QgsCategorizedSymbolRenderer('diam',[QgsRendererCategory(v,QgsSymbol.defaultSymbol(arc.geometryType()),str(v)) for v in (50,75,100)]))
    pr.addMapLayers([arc,node]); c.setExtent(QgsRectangle(700000,8190000,705000,8194000)); desenha()
    a=pos(); zoom(); base=len(consultas(a)); ok('sem plugin consulta a cada zoom',base>=10,base)
    P.ativar(); r=espera(lambda: len(P.copias)==2); ok('baixou 2 camadas',r,P.falhas); desenha()
    ok('copias fora do projeto',len(pr.mapLayers())==2 and len(pr.layerTreeRoot().findLayers())==2)
    ok('tela usa ogr',all(l.providerType()=='ogr' for l in c.layers()))
    QTest.qWait(1000); a=pos(); zoom(); n=len(consultas(a)); ok('com cache zero consultas no zoom',n==0,n)
    cp=P.copias[arc.id()].layer; p('campos copia',cp.fields().names(),cp.featureCount())
    ok('simbologia igual',cp.renderer().type()=='categorizedSymbol')
    ok('copia recusa edicao',cp.startEditing() is False)
    cp.setReadOnly(False); e=cp.startEditing(); w=False
    if e: cp.deleteFeature(next(cp.getFeatures()).id()); w=cp.commitChanges()
    ok('arquivo recusa gravacao mesmo sem a trava do QGIS',not w,f'editou={e}'); cp.rollBack() if cp.isEditable() else None; cp.setReadOnly(True)
    # ordem / arvore
    pr.layerTreeRoot().findLayer(node.id()).setItemVisibilityChecked(False); desenha()
    ok('ocultar na arvore funciona',[l.name() for l in c.layers()]==['v_edit_arc'] and c.layers()[0].providerType()=='ogr')
    pr.layerTreeRoot().findLayer(node.id()).setItemVisibilityChecked(True); desenha()
    arc.selectByExpression("arc_id in ('5','6')"); ok('selecao aparece',cp.selectedFeatureCount()==2)
    # estilo com coluna nova
    arc.setRenderer(QgsCategorizedSymbolRenderer('fid',[QgsRendererCategory(1,QgsSymbol.defaultSymbol(arc.geometryType()),'1')])); arc.emitStyleChanged()
    ok('estilo com coluna nova rebaixa',espera(lambda: arc.id() in P.copias and 'fid' in P.copias[arc.id()].layer.fields().names() ))
    # salvar projeto
    pr.write('/home/teste/p.qgs'); s=open('/home/teste/p.qgs').read(); ok('projeto salvo sem copia','.gpkg' not in s and 'providerKey="ogr"' not in s)
    # Giswater real
    from giswater import global_vars; from giswater.libs import lib_vars
    from giswater.core.toolbars.dialog import GwAction; from giswater.core.toolbars.maptool import GwMaptool
    from giswater.core.toolbars import buttons as B
    p('giswater', B.GwArcDivideButton.__mro__[1].__name__, GwAction.__module__)
    tb=iface.addToolBar('gw'); tb.setProperty('gw_name','edit'); ag=QActionGroup(iface.mainWindow())
    visto=[]
    class Falso(GwAction):
        def clicked_event(self): visto.append((self.action.objectName(),P.modo))
    F={n:Falso('',n,n,tb,ag) for n in ('GwSearchButton','GwSelectorButton','GwFeatureDeleteButton','GwNovoQualquer')}
    P._ligar_giswater()
    F['GwSearchButton'].action.trigger(); ok('consulta do Giswater mantem local',P.modo=='local')
    for n in ('GwSelectorButton','GwFeatureDeleteButton','GwNovoQualquer'):
        espera(lambda: len(P.copias)==2); QTest.mouseClick(tb.widgetForAction(F[n].action),Qt.LeftButton)
        ok(n+' vai ao banco antes do Giswater',visto[-1]==(n,'banco') and all(l.providerType()=='postgres' for l in c.layers()),visto[-1])
        P.voltar_local()
    ok('volta e baixa de novo',espera(lambda: len(P.copias)==2)); 
    try:
        mt=B.GwArcDivideButton('','GwArcDivideButton','x',None,None)
    except Exception as ex: p('maptool real nao instanciou:',repr(ex)); mt=None
    if mt:
        mt.action=QAction('x'); c.setMapTool(mt); ok('maptool real vai ao banco',P.modo=='banco'); iface.actionPan().trigger(); P.voltar_local(); espera(lambda: len(P.copias)==2)
    # edicao de verdade
    arc.startEditing(); ok('lapis vai ao banco',P.modo=='banco' and not P.copias and c.layers()[0].providerType()=='postgres')
    f=next(arc.getFeatures("arc_id='10'")); arc.changeAttributeValue(f.id(),arc.fields().indexOf('fid'),1); arc.deleteFeature(next(arc.getFeatures("arc_id='11'")).id())
    ok('bloqueia volta com edicao aberta',P.voltar_local() is False)
    ok('grava no banco',arc.commitChanges(),arc.commitErrors()); ok('volta depois de salvar',P.voltar_local())
    espera(lambda: len(P.copias)==2); cp=P.copias[arc.id()].layer; ok('copia nova traz a edicao',cp.featureCount()==59999,cp.featureCount())
    # edicao durante download
    P.atualizar(); node.startEditing(); QTest.qWait(3000); ok('download em curso nao volta apos editar',P.modo=='banco' and not P.copias and not P.baixando); node.rollBack(); P.voltar_local(); espera(lambda: len(P.copias)==2)
    # filtro
    arc.setSubsetString("diam=50"); ok('filtro rebaixa',espera(lambda: arc.id() in P.copias and P.copias[arc.id()].layer.featureCount()<25000)); arc.setSubsetString(''); espera(lambda: len(P.copias)==2)
    # filtro trocado com o download da mesma camada em curso
    P.atualizar(); ok('download em curso antes do filtro',espera(lambda: arc.id() in P.baixando,10))
    arc.setSubsetString("diam=75")
    ok('filtro durante download instala a copia filtrada',espera(lambda: not P.baixando and arc.id() in P.copias and P.copias[arc.id()].layer.featureCount()<25000) and arc.id() not in P.falhas,(P.falhas,P.copias[arc.id()].layer.featureCount() if arc.id() in P.copias else None))
    arc.setSubsetString(''); espera(lambda: not P.baixando and len(P.copias)==2 and P.copias[arc.id()].layer.featureCount()>25000)
    # queda de conexao
    P.atualizar(); 
    for i in range(200):
        QTest.qWait(3)
        os.system("PGPASSWORD=x psql -h 127.0.0.1 -U teste redes -qAtc \"select pg_terminate_backend(pid) from pg_stat_activity where pid<>pg_backend_pid() and datname='redes'\" >/dev/null 2>&1")
        if not P.baixando: break
    espera(lambda: not P.baixando); p('queda: falhas',P.falhas, {k[:12]:v.layer.featureCount() for k,v in P.copias.items()})
    ok('nenhuma copia incompleta',all(v.layer.featureCount() in(59999,50000) for v in P.copias.values()))
    QTest.qWait(500); iface.mainWindow().grab().save('/home/teste/tela.png')
    pasta=P.pasta; pr.clear(); QTest.qWait(2500); ok('limpa ao fechar',not os.path.exists(pasta) and not P.ativo)
    qu.unloadPlugin('cache_local_mapa'); ok('descarrega',True)
  except Exception: p(traceback.format_exc())
  p('FIM'); os._exit(0)
QTimer.singleShot(3000,main)

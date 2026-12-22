# -*- coding: utf-8 -*-
"""
Cache Local do Mapa

Regra central: a cópia local serve só para desenhar a tela. As camadas do
projeto continuam sempre ligadas ao PostGIS. A cópia não é adicionada ao
projeto, portanto não aparece na árvore, não pode ser ativada nem editada, e
não existe neste código nenhuma rotina que grave da cópia para o banco.
"""
import hashlib
import json
import os
import shutil
import stat
import time
import uuid
from functools import partial

from qgis.PyQt.QtCore import QDateTime, QLockFile, QObject, Qt, QTimer
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import (
    QAction, QApplication, QCheckBox, QDialog, QDialogButtonBox, QDockWidget,
    QLabel, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QToolBar,
    QVBoxLayout)
from qgis.PyQt.QtXml import QDomDocument
from qgis.core import (
    Qgis, QgsApplication, QgsCoordinateTransform, QgsDataSourceUri, QgsFeature,
    QgsFeatureRequest, QgsGeometry, QgsMapLayer, QgsMessageLog, QgsProject,
    QgsReadWriteContext, QgsRectangle, QgsRenderContext, QgsSettings, QgsTask,
    QgsVectorFileWriter, QgsVectorFileWriterTask, QgsVectorLayer)

TITULO = 'CacheGiswater'
REPO_URL = ('https://github.com/engmarcosjr/CacheGiswater/'
            'releases/latest/download/plugins.xml')
LOCAL, BANCO = 'local', 'banco'
MAX_SIMULTANEOS = 3
MAX_SELECAO = 5000

# Ferramentas do Giswater que não alteram a rede nem os filtros do mapa.
# Qualquer outra ferramenta Gw*, inclusive desconhecida, passa para o banco.
GW_CONSULTA = {
    'GwInfoButton', 'GwSearchButton', 'GwProfileButton', 'GwPrintButton',
    'GwProjectCheckButton', 'GwFlowTraceButton', 'GwFlowExitButton',
    'GwLayerStyleChangeButton',
}

# Ferramentas de filtro/seletor do Giswater: ao voltar, mesclam as novas
# feições no cache local sem descartar o que já foi baixado.
GW_SELETORES = {
    'GwSelectorButton', 'GwDateSelectorButton', 'GwGo2EpaSelectorButton',
}

ESTILO = (QgsMapLayer.Symbology | QgsMapLayer.Labeling | QgsMapLayer.Rendering
          | QgsMapLayer.Diagrams)


def log(msg, nivel=Qgis.Info):
    QgsMessageLog.logMessage(msg, TITULO, nivel)


def eh_postgis(layer):
    return (isinstance(layer, QgsVectorLayer) and layer.isValid()
            and layer.providerType() == 'postgres' and layer.isSpatial())


def campos_do_estilo(layer):
    """Campos que simbologia e rótulos usam, ou None se forem todos."""
    if layer.diagramRenderer() is not None or layer.renderer() is None:
        return None
    nomes = set(layer.renderer().usedAttributes(QgsRenderContext()))
    if layer.labelsEnabled() and layer.labeling():
        for pid in layer.labeling().subProviders():
            cfg = layer.labeling().settings(pid)
            nomes |= set(cfg.referencedFields(QgsRenderContext()))
    if QgsFeatureRequest.ALL_ATTRIBUTES in nomes:
        return None
    # usedAttributes pode devolver nomes entre aspas ou expressões
    nomes = {n.strip('"') for n in nomes}
    existentes = set(layer.fields().names())
    return {n for n in nomes if n in existentes}


def campo_chave(layer):
    pks = layer.primaryKeyAttributes()
    return layer.fields().at(pks[0]).name() if len(pks) == 1 else None


def coluna_update(layer):
    """Coluna de data de última alteração usada no sync incremental."""
    for nome in ('lastupdate', 'tstamp'):
        if layer.fields().indexOf(nome) >= 0:
            return nome
    return None


def _fmt_data(val):
    if val is None:
        return None
    if isinstance(val, QDateTime):
        return val.toString(Qt.DateFormat.ISODate) if val.isValid() else None
    if hasattr(val, 'isoformat'):
        return val.isoformat()
    s = str(val).strip()
    return s or None


def contar_no_banco(task, fonte, col_upd=None, retangulo=None):
    """
    Roda em segundo plano: contagem exata, sem estimativa.

    Devolve {'total': n}, nunca o número puro: QgsTask.fromFunction só
    repassa o retorno a on_finished quando ele é verdadeiro, e uma camada
    vazia (total 0) chegaria como "sem resultado".
    """
    uri = QgsDataSourceUri(fonte)
    uri.setUseEstimatedMetadata(False)
    camada = QgsVectorLayer(uri.uri(False), 'contagem', 'postgres')
    if not camada.isValid():
        return {'total': -1}
    if retangulo is not None:
        req = (QgsFeatureRequest()
               .setFilterRect(QgsRectangle(*retangulo))
               .setFlags(QgsFeatureRequest.NoGeometry)
               .setSubsetOfAttributes([]))
        total = sum(1 for _ in camada.getFeatures(req))
        return {'total': total, 'max_upd': None}
    total = camada.dataProvider().featureCount()
    max_upd = None
    if col_upd:
        idx = camada.fields().indexOf(col_upd)
        if idx >= 0:
            max_upd = _fmt_data(camada.maximumValue(idx))
    return {'total': total, 'max_upd': max_upd}


def buscar_delta_no_banco(task, fonte, chave, col_upd, ultimo_upd,
                          chaves_locais, campos_baixar):
    """
    Roda em segundo plano: compara IDs e busca feições alteradas desde ultimo_upd.
    Devolve apenas tipos puros Python (bytes/dict/set/str) para cruzar threads.
    """
    uri = QgsDataSourceUri(fonte)
    uri.setUseEstimatedMetadata(False)
    camada = QgsVectorLayer(uri.uri(False), 'delta', 'postgres')
    if not camada.isValid():
        return {'erro': 'não foi possível conectar ao banco'}

    idx_pk = camada.fields().indexOf(chave)
    idx_upd = camada.fields().indexOf(col_upd)
    if idx_pk < 0 or idx_upd < 0:
        return {'completo': True}

    req_ids = QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry)
    req_ids.setSubsetOfAttributes([idx_pk])
    ids_banco = {str(f[chave]) for f in camada.getFeatures(req_ids)}
    removidos = chaves_locais - ids_banco
    faltando = ids_banco - chaves_locais

    # Outra cidade ou recorte grande ainda não presente no cache local
    if len(faltando) > 500:
        return {'mesclar_completo': True}

    max_upd = _fmt_data(camada.maximumValue(idx_upd)) or ultimo_upd
    filtro = "\"%s\" >= '%s'" % (col_upd, ultimo_upd.replace("'", "''"))
    if faltando:
        tipo_pk = camada.fields().at(idx_pk).type()
        if tipo_pk in (2, 4, 6):  # Int / LongLong
            lista_pk = ','.join(faltando)
        else:
            lista_pk = ','.join("'%s'" % p.replace("'", "''") for p in faltando)
        filtro = '(%s) OR ("%s" IN (%s))' % (filtro, chave, lista_pk)
    req_upd = QgsFeatureRequest().setFilterExpression(filtro)
    if campos_baixar is not None:
        idxs = [camada.fields().indexOf(c) for c in campos_baixar
                if camada.fields().indexOf(c) >= 0]
        if idx_pk not in idxs:
            idxs.append(idx_pk)
        req_upd.setSubsetOfAttributes(idxs)

    alterados = []
    limite = max(5000, int(len(ids_banco) * 0.3))
    for f in camada.getFeatures(req_upd):
        if task.isCanceled():
            return {'cancelado': True}
        pk = str(f[chave])
        geom = f.geometry()
        wkb = bytes(geom.asWkb()) if geom and not geom.isNull() else None
        if campos_baixar is None:
            attrs = {n: f[n] for n in camada.fields().names()}
        else:
            attrs = {n: f[n] for n in campos_baixar
                     if camada.fields().indexOf(n) >= 0}
        alterados.append((pk, wkb, attrs))
        if len(alterados) > limite:
            return {'completo': True}

    return {
        'sem_mudanca': (not alterados and not removidos),
        'removidos': removidos,
        'alterados': alterados,
        'max_upd': max_upd,
    }


class Copia:
    def __init__(self, layer, caminho, campos, chave, hora,
                 ultimo_update=None, coluna_update=None, parcial=False):
        self.layer = layer
        self.caminho = caminho
        self.campos = campos    # None = todos
        self.chave = chave
        self.hora = hora
        self.ultimo_update = ultimo_update
        self.coluna_update = coluna_update
        self.parcial = parcial


class CacheLocalPlugin(QObject):

    def __init__(self, iface):
        super().__init__()
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.modo = LOCAL
        self.ativo = False
        self.copias = {}        # id da camada original -> Copia
        self.fila = []
        self.fila_completa = []  # downloads completos em segundo plano
        self.baixando = {}      # id -> (caminho do arquivo, tarefa)
        self.falhas = {}        # id -> motivo
        self.geracao = 0
        self.desatualizado = False
        self.aplicando = False
        self.pasta = None
        self.pasta_persistente = False
        self.trava = None
        self.conexoes = {}      # id -> [(sinal, slot)]
        self.sujas = set()      # id de camadas alteradas no banco desde o último cache
        self.mesclar = set()    # id de camadas para mesclar com a cópia existente
        self.sync_pendentes = set()  # id de camadas com cópia salva para sincronizar
        self.auto_banco = False # True se entrou no banco por gatilho automático
        self.gw_usado = False   # True se ferramenta Giswater foi usada no modo banco
        self.seletor_usado = False  # True se seletor do Giswater foi usado
        self._ultimo_gw = 0.0
        self.gw_ligados = []
        self._tarefas = []      # referências Python das tarefas em andamento

    # ------------------------------------------------------------------ GUI

    def initGui(self):
        icone = QIcon(os.path.join(os.path.dirname(__file__), 'icon.svg'))
        self.barra = self.iface.addToolBar('CacheGiswater')
        self.barra.setObjectName('CacheLocalMapa')

        self.rotulo = QLabel()
        self.rotulo.setObjectName('CacheLocalEstado')
        self.barra.addWidget(self.rotulo)

        janela = self.iface.mainWindow()
        self.ac_atualizar = QAction(icone, 'Atualizar mapa', janela)
        self.ac_atualizar.setToolTip('Baixar de novo as camadas do banco')
        self.ac_atualizar.triggered.connect(self.atualizar)

        self.ac_modo = QAction('Editar no banco', janela)
        self.ac_modo.triggered.connect(self.alternar)

        self.ac_config = QAction('Camadas…', janela)
        self.ac_config.setToolTip('Escolher quais camadas usam a cópia local')
        self.ac_config.triggered.connect(self.configurar)

        for ac in (self.ac_atualizar, self.ac_modo, self.ac_config):
            self.barra.addAction(ac)
            self.iface.addPluginToMenu('CacheGiswater', ac)

        # Agrupa várias mudanças de estilo em uma sincronização só
        self.estilos_pendentes = set()
        self.timer_estilo = QTimer(self)
        self.timer_estilo.setSingleShot(True)
        self.timer_estilo.setInterval(200)
        self.timer_estilo.timeout.connect(self._sincronizar_estilos)

        # O Giswater recria a barra dele ao recarregar; por isso reexamina
        self.timer_gw = QTimer(self)
        self.timer_gw.setInterval(3000)
        self.timer_gw.timeout.connect(self._ligar_giswater)

        projeto = QgsProject.instance()
        self.iface.projectRead.connect(self._projeto_aberto)
        projeto.layersAdded.connect(self._camadas_adicionadas)
        projeto.layersWillBeRemoved.connect(self._camadas_removidas)
        projeto.aboutToBeCleared.connect(self.desativar)
        self.canvas.layersChanged.connect(self._aplicar)
        self.canvas.mapToolSet.connect(self._ferramenta_trocada)

        self._registrar_repositorio()
        self._limpar_sessoes_antigas()
        self._mostrar_estado()
        if projeto.mapLayers():
            QTimer.singleShot(0, self._projeto_aberto)

    def unload(self):
        projeto = QgsProject.instance()
        for sinal, slot in (
                (self.iface.projectRead, self._projeto_aberto),
                (projeto.layersAdded, self._camadas_adicionadas),
                (projeto.layersWillBeRemoved, self._camadas_removidas),
                (projeto.aboutToBeCleared, self.desativar),
                (self.canvas.layersChanged, self._aplicar),
                (self.canvas.mapToolSet, self._ferramenta_trocada)):
            self._desligar(sinal, slot)
        self.desativar()
        for ac in (self.ac_atualizar, self.ac_modo, self.ac_config):
            self.iface.removePluginMenu('CacheGiswater', ac)
        self.barra.deleteLater()

    @staticmethod
    def _registrar_repositorio():
        s = QgsSettings()
        chave = 'app/plugin_repositories/CacheGiswater'
        if s.value(chave + '/url', '') != REPO_URL:
            s.setValue(chave + '/url', REPO_URL)
            s.setValue(chave + '/enabled', True)
        try:
            import pyplugin_installer
            from pyplugin_installer.installer_data import repositories
            if 'CacheGiswater' not in repositories.all():
                repositories.load()
                inst = pyplugin_installer.instance()
                if inst is not None and hasattr(inst, 'reloadAndExportData'):
                    inst.reloadAndExportData()
        except Exception:
            pass

    @staticmethod
    def _desligar(sinal, slot):
        try:
            sinal.disconnect(slot)
        except (TypeError, RuntimeError):
            pass

    def _avisar(self, texto, nivel=Qgis.Info, segundos=6):
        self.iface.messageBar().pushMessage(TITULO, texto, nivel, segundos)
        log(texto, nivel)

    def _mostrar_estado(self):
        cor = '#5f6b73'
        if not self.ativo:
            texto = 'CACHE DESLIGADO'
        elif self.modo == BANCO:
            texto, cor = 'EDIÇÃO NO BANCO', '#b3261e'
        else:
            faltam = len(self.fila) + len(self.fila_completa) + len(self.baixando)
            if self.copias:
                hora = min(c.hora for c in self.copias.values())
                texto = 'VISUALIZAÇÃO LOCAL ' + time.strftime(
                    '%H:%M', time.localtime(hora))
                cor = '#1b6e3c'
                if self.desatualizado:
                    texto += ' · pode ter mudado'
                    cor = '#8a5a00'
            else:
                texto = 'LENDO DO BANCO'
            if faltam:
                texto += ' · baixando %d' % faltam
            if self.falhas:
                texto += ' · %d não atualizada(s)' % len(self.falhas)
                cor = '#8a5a00'
        self.rotulo.setText(texto)
        self.rotulo.setStyleSheet(
            'QLabel{background:%s;color:white;font-weight:bold;'
            'padding:3px 8px;border-radius:3px;margin:2px}' % cor)
        self.rotulo.setToolTip('\n'.join(self.falhas.values()))
        self.ac_modo.setText('Voltar à cópia local' if self.modo == BANCO
                             else 'Editar no banco')
        self.ac_modo.setEnabled(self.ativo)

    # -------------------------------------------------------- ciclo de vida

    def _projeto_aberto(self, *_):
        # Deixa o Giswater terminar a própria carga primeiro
        QTimer.singleShot(500, self._ativar_se_automatico)

    def _ativar_se_automatico(self):
        if QgsSettings().value('cache_local_mapa/automatico', True, type=bool):
            self.ativar()

    def ativar(self):
        if self.ativo:
            return
        if not any(eh_postgis(l)
                   for l in QgsProject.instance().mapLayers().values()):
            return
        self._abrir_pasta()
        self.ativo = True
        self.modo = LOCAL
        self.sujas.clear()
        self.sync_pendentes.clear()
        self._carregar_manifesto()
        self._camadas_adicionadas(QgsProject.instance().mapLayers().values())
        self._ligar_giswater()
        self.timer_gw.start()
        # Pode já haver edição em curso quando o plugin é ligado
        if self._em_edicao():
            self.entrar_banco('já existe camada em edição')
        self._enfileirar_todas()
        self._aplicar()
        self._mostrar_estado()

    def desativar(self, *_):
        self.ativo = False
        self.timer_gw.stop()
        self.timer_estilo.stop()
        self.estilos_pendentes.clear()
        self._cancelar_downloads()
        for lid in list(self.conexoes):
            self._soltar_camada(lid)
        self._devolver_tela()
        self._salvar_manifesto()
        self._descartar_copias(apagar=not self.pasta_persistente)
        self.sujas.clear()
        self.mesclar.clear()
        self.sync_pendentes.clear()
        self.auto_banco = False
        self.gw_usado = False
        self.seletor_usado = False
        self.falhas.clear()
        self.modo = LOCAL
        self.desatualizado = False
        self._desligar_giswater()
        self._fechar_pasta()
        self._mostrar_estado()

    # ---------------------------------------------------------- arquivos

    @staticmethod
    def _raiz():
        return os.path.join(QgsApplication.qgisSettingsDirPath(),
                            'cache_local_mapa')

    @staticmethod
    def _chave_projeto():
        proj = QgsProject.instance()
        partes = [proj.fileName() or '']
        fontes = sorted(l.source() for l in proj.mapLayers().values()
                        if eh_postgis(l))
        partes.extend(fontes)
        return hashlib.sha1('|'.join(partes).encode('utf-8')).hexdigest()[:16]

    def _abrir_pasta(self):
        pasta_proj = os.path.join(self._raiz(), 'proj_' + self._chave_projeto())
        os.makedirs(pasta_proj, exist_ok=True)
        trava = QLockFile(os.path.join(pasta_proj, 'em_uso.lock'))
        trava.setStaleLockTime(0)
        if trava.tryLock(0):
            self.pasta = pasta_proj
            self.pasta_persistente = True
            self.trava = trava
            return
        # Outro QGIS já está usando o cache deste projeto; usa sessão isolada
        self.pasta = os.path.join(self._raiz(), 'sessao_' + uuid.uuid4().hex)
        os.makedirs(self.pasta, exist_ok=True)
        self.pasta_persistente = False
        self.trava = QLockFile(os.path.join(self.pasta, 'em_uso.lock'))
        self.trava.setStaleLockTime(0)
        self.trava.tryLock(0)

    def _fechar_pasta(self):
        if self.trava:
            self.trava.unlock()
            self.trava = None
        if self.pasta:
            if not self.pasta_persistente:
                self._apagar_pasta(self.pasta)
            self.pasta = None
            self.pasta_persistente = False

    def _caminho_manifesto(self):
        return os.path.join(self.pasta, 'manifesto.json')

    def _carregar_manifesto(self):
        if not self.pasta_persistente:
            return
        arq = self._caminho_manifesto()
        if not os.path.isfile(arq):
            return
        try:
            with open(arq, 'r', encoding='utf-8') as f:
                dados = json.load(f)
        except (OSError, ValueError):
            return

        excluidas = self._excluidas()
        for lid, item in dados.items():
            if lid in excluidas:
                continue
            original = QgsProject.instance().mapLayer(lid)
            if not eh_postgis(original):
                continue
            if item.get('subset', '') != (original.subsetString() or ''):
                continue
            campos = campos_do_estilo(original)
            chave = campo_chave(original)
            if campos is not None and chave:
                campos.add(chave)
            campos_salvos = item.get('campos')
            campos_salvos_set = set(campos_salvos) if campos_salvos is not None else None
            if campos != campos_salvos_set:
                continue
            caminho = os.path.join(self.pasta, item.get('arquivo', ''))
            if not os.path.isfile(caminho):
                continue
            try:
                os.chmod(caminho, stat.S_IREAD)
            except OSError:
                pass
            local = QgsVectorLayer(caminho + '|layername=dados',
                                   original.name(), 'ogr')
            if not local.isValid():
                continue
            local.setReadOnly(True)
            local.setCrs(original.crs())
            self._copiar_estilo(original, local)
            local.repaintRequested.connect(self._marcar_desatualizado)
            self.copias[lid] = Copia(
                local, caminho, campos, chave,
                float(item.get('hora', time.time())),
                item.get('ultimo_update'), item.get('coluna_update'))
            self.sync_pendentes.add(lid)
        if self.copias:
            log('Cache restaurado do disco para %d camada(s).' % len(self.copias))

    def _salvar_manifesto(self):
        if not self.pasta_persistente or not self.pasta:
            return
        dados = {}
        for lid, c in self.copias.items():
            if c.parcial:
                continue
            layer = QgsProject.instance().mapLayer(lid)
            dados[lid] = {
                'arquivo': os.path.basename(c.caminho),
                'campos': sorted(c.campos) if c.campos is not None else None,
                'chave': c.chave,
                'hora': c.hora,
                'ultimo_update': c.ultimo_update,
                'coluna_update': c.coluna_update,
                'subset': (layer.subsetString() or '') if layer else '',
            }
        arq = self._caminho_manifesto()
        tmp = arq + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(dados, f, ensure_ascii=False, indent=2)
            os.replace(tmp, arq)
        except OSError:
            pass

    @staticmethod
    def _apagar_arquivo(caminho):
        try:
            os.chmod(caminho, stat.S_IREAD | stat.S_IWRITE)
            os.remove(caminho)
        except OSError:
            pass  # no Windows pode seguir aberto; sai na próxima abertura

    def _apagar_pasta(self, pasta):
        for nome in os.listdir(pasta):
            self._apagar_arquivo(os.path.join(pasta, nome))
        shutil.rmtree(pasta, ignore_errors=True)

    def _limpar_sessoes_antigas(self):
        """Remove sobras de sessões encerradas; preserva outro QGIS aberto."""
        raiz = self._raiz()
        if not os.path.isdir(raiz):
            return
        for nome in os.listdir(raiz):
            if nome.startswith('proj_'):
                continue
            pasta = os.path.join(raiz, nome)
            if not os.path.isdir(pasta):
                continue
            trava = QLockFile(os.path.join(pasta, 'em_uso.lock'))
            trava.setStaleLockTime(0)
            if trava.tryLock(0):
                trava.unlock()
                self._apagar_pasta(pasta)

    # ----------------------------------------------------- troca da tela

    def _excluidas(self):
        return set(QgsProject.instance().readListEntry(
            'cache_local_mapa', 'excluidas')[0])

    def _enfileirar_todas(self):
        """Prioriza camadas visíveis na tela; ocultas vão para a fila completa."""
        excluidas = self._excluidas()
        visiveis = {l.id() for l in self.canvas.layers()}
        for lid, layer in QgsProject.instance().mapLayers().items():
            if not eh_postgis(layer) or lid in excluidas or lid in self.falhas:
                continue
            if (lid in self.baixando or lid in self.fila
                    or lid in self.fila_completa):
                continue
            if lid not in self.copias or lid in self.sync_pendentes:
                destino = self.fila if lid in visiveis else self.fila_completa
                destino.append(lid)

    def _aplicar(self, *_):
        """Troca, só na tela, cada camada PostGIS pela cópia correspondente."""
        if self.aplicando or not self.ativo or self.modo != LOCAL:
            return
        excluidas = self._excluidas()
        atuais = self.canvas.layers()
        novas = []
        for layer in atuais:
            copia = self.copias.get(layer.id())
            if copia:
                novas.append(copia.layer)
                continue
            novas.append(layer)
            lid = layer.id()
            if (eh_postgis(layer) and lid not in excluidas
                    and lid not in self.falhas and lid not in self.baixando
                    and lid not in self.fila):
                self.fila.append(lid)
        if [l.id() for l in novas] != [l.id() for l in atuais]:
            self.aplicando = True
            try:
                self.canvas.setLayers(novas)
            finally:
                self.aplicando = False
        self._andar_fila()

    def _devolver_tela(self):
        """Volta a desenhar as camadas originais, conforme a árvore."""
        self.aplicando = True
        try:
            self.iface.layerTreeCanvasBridge().setCanvasLayers()
        finally:
            self.aplicando = False

    def _redesenhar(self):
        self._devolver_tela()
        self._aplicar()

    # --------------------------------------------------------- download

    def _extensao_camada(self, layer):
        """Extensão atual da tela convertida para o CRS da camada."""
        ext = self.canvas.extent()
        if ext.isEmpty():
            return None
        crs_tela = self.canvas.mapSettings().destinationCrs()
        if crs_tela.isValid() and layer.crs().isValid() and crs_tela != layer.crs():
            try:
                ct = QgsCoordinateTransform(crs_tela, layer.crs(),
                                            QgsProject.instance())
                ext = ct.transformBoundingBox(ext)
            except Exception:
                return None
        return None if ext.isEmpty() else ext

    def _andar_fila(self):
        while self.fila and len(self.baixando) < MAX_SIMULTANEOS:
            lid = self.fila.pop(0)
            layer = QgsProject.instance().mapLayer(lid)
            if not eh_postgis(layer):
                continue
            copia = self.copias.get(lid)
            if (lid in self.sync_pendentes and copia
                    and lid not in self.mesclar and copia.chave
                    and copia.ultimo_update and copia.coluna_update):
                self._sincronizar_delta(layer, copia)
            else:
                parcial = (copia is None and lid not in self.mesclar
                           and not self.canvas.extent().isEmpty())
                self._baixar(layer, parcial=parcial)
        while not self.fila and self.fila_completa and len(self.baixando) < MAX_SIMULTANEOS:
            lid = self.fila_completa.pop(0)
            layer = QgsProject.instance().mapLayer(lid)
            if not eh_postgis(layer):
                continue
            copia = self.copias.get(lid)
            if (lid in self.sync_pendentes and copia
                    and lid not in self.mesclar and copia.chave
                    and copia.ultimo_update and copia.coluna_update):
                self._sincronizar_delta(layer, copia)
            else:
                self._baixar(layer, parcial=False)
        self._mostrar_estado()

    def _baixar(self, layer, parcial=False):
        lid = layer.id()
        chave = campo_chave(layer)
        col_upd = coluna_update(layer)
        campos = campos_do_estilo(layer)
        if campos is not None and chave:
            campos.add(chave)

        op = QgsVectorFileWriter.SaveVectorOptions()
        op.driverName = 'GPKG'
        op.layerName = 'dados'
        op.fileEncoding = 'UTF-8'
        # Nomes próprios para não colidir com colunas "fid"/"geom" da origem
        op.layerOptions = ['FID=_cache_fid', 'GEOMETRY_NAME=_cache_geom',
                           'SPATIAL_INDEX=YES']
        if campos:
            op.attributes = [layer.fields().indexOf(c) for c in campos]
        elif campos is not None:
            op.skipAttributeCreation = True

        retangulo = None
        if parcial:
            rect = self._extensao_camada(layer)
            if rect is not None:
                op.filterExtent = rect
                retangulo = (rect.xMinimum(), rect.yMinimum(),
                             rect.xMaximum(), rect.yMaximum())
            else:
                parcial = False

        caminho = os.path.join(self.pasta, uuid.uuid4().hex + '.gpkg')
        tarefa = QgsVectorFileWriterTask(layer, caminho, op)
        ger = self.geracao
        dados = (lid, ger, caminho, campos, chave, time.time(),
                 col_upd, parcial, retangulo)
        tarefa.writeComplete.connect(
            lambda *_: self._conferir(tarefa, dados))
        tarefa.errorOccurred.connect(
            lambda _cod, msg: self._falhou(tarefa, dados, msg))
        self.baixando[lid] = (caminho, tarefa)
        self._tarefas.append(tarefa)
        QgsApplication.taskManager().addTask(tarefa)

    def _sincronizar_delta(self, layer, copia):
        lid = layer.id()
        ger = self.geracao
        chave = copia.chave
        req = QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry)
        req.setSubsetOfAttributes([chave], copia.layer.fields())
        chaves_locais = {str(f[chave]) for f in copia.layer.getFeatures(req)}
        caminho_delta = os.path.join(self.pasta, uuid.uuid4().hex + '.gpkg')
        dados = (lid, ger, caminho_delta, copia.campos, chave, time.time(),
                 copia.coluna_update)

        tarefa = QgsTask.fromFunction(
            'Sincronizando ' + layer.name(),
            buscar_delta_no_banco,
            fonte=layer.source(),
            chave=chave,
            col_upd=copia.coluna_update,
            ultimo_upd=copia.ultimo_update,
            chaves_locais=chaves_locais,
            campos_baixar=copia.campos,
            on_finished=lambda erro, res=None:
                self._aplicar_delta(tarefa, dados, erro, res))
        self.baixando[lid] = (caminho_delta, tarefa)
        self._tarefas.append(tarefa)
        QgsApplication.taskManager().addTask(tarefa)

    def _aplicar_delta(self, tarefa, dados, erro, res):
        self._esquecer(tarefa)
        lid, _ger, caminho_novo, campos, chave, hora, col_upd = dados
        if not self._vigente(dados):
            return
        self.baixando.pop(lid, None)
        self.sync_pendentes.discard(lid)
        original = QgsProject.instance().mapLayer(lid)
        antiga = self.copias.get(lid)
        if original is None or antiga is None:
            self._andar_fila()
            return

        if erro is not None or not res or res.get('cancelado'):
            self.falhas[lid] = '%s: falha ao sincronizar alterações' % original.name()
            self._andar_fila()
            return
        if 'erro' in res:
            self.falhas[lid] = '%s: %s' % (original.name(), res['erro'])
            self._avisar('%s: %s. Mantida a cópia local.' % (
                original.name(), res['erro']), Qgis.Warning)
            self._andar_fila()
            return
        if res.get('mesclar_completo'):
            self.mesclar.add(lid)
            self._baixar(original)
            self._andar_fila()
            return
        if res.get('completo'):
            self._baixar(original)
            self._andar_fila()
            return

        if res.get('sem_mudanca'):
            antiga.hora = hora
            antiga.ultimo_update = res.get('max_upd') or antiga.ultimo_update
            self.falhas.pop(lid, None)
            self._salvar_manifesto()
            log('%s: sem alterações no banco (%.1f s)'
                % (original.name(), time.time() - hora))
            self._andar_fila()
            return

        removidos = res.get('removidos', set())
        alterados = res.get('alterados', [])
        pks_alt = {pk for pk, _wkb, _attrs in alterados}
        pks_remover = removidos | pks_alt

        try:
            shutil.copy2(antiga.caminho, caminho_novo)
            os.chmod(caminho_novo, stat.S_IREAD | stat.S_IWRITE)
        except OSError as e:
            self._apagar_arquivo(caminho_novo)
            self._falhou(None, dados, 'erro ao preparar cópia: %s' % e)
            return

        local = QgsVectorLayer(caminho_novo + '|layername=dados',
                               original.name(), 'ogr')
        if not local.isValid():
            self._apagar_arquivo(caminho_novo)
            self._baixar(original)
            self._andar_fila()
            return

        prov = local.dataProvider()
        if pks_remover:
            req = QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry)
            req.setSubsetOfAttributes([chave], local.fields())
            fids = [f.id() for f in local.getFeatures(req)
                    if str(f[chave]) in pks_remover]
            if fids:
                prov.deleteFeatures(fids)

        if alterados:
            campos_dest = local.fields()
            mapa = [(i, campos_dest.at(i).name())
                    for i in range(campos_dest.count())
                    if campos_dest.at(i).name() != '_cache_fid']
            novas = []
            for _pk, wkb, attrs in alterados:
                feat = QgsFeature(campos_dest)
                if wkb is not None:
                    geom = QgsGeometry()
                    geom.fromWkb(wkb)
                    feat.setGeometry(geom)
                for idx_dest, nome in mapa:
                    if nome in attrs:
                        feat.setAttribute(idx_dest, attrs[nome])
                novas.append(feat)
            if novas:
                prov.addFeatures(novas)

        local.updateExtents()
        os.chmod(caminho_novo, stat.S_IREAD)
        local.setReadOnly(True)
        local.setCrs(original.crs())
        self._copiar_estilo(original, local)
        local.repaintRequested.connect(self._marcar_desatualizado)

        self.copias[lid] = Copia(
            local, caminho_novo, campos, chave, hora,
            res.get('max_upd') or antiga.ultimo_update, col_upd)
        self.falhas.pop(lid, None)
        self._copiar_selecao(lid)
        self._redesenhar()
        self._descartar(antiga)
        self._salvar_manifesto()
        log('%s: delta aplicado (-%d / +%d) em %.1f s'
            % (original.name(), len(removidos), len(alterados),
               time.time() - hora))
        self._andar_fila()

    def _vigente(self, dados):
        """
        O download ainda é o que vale para a camada. A geração não basta:
        _rebaixar cancela uma tarefa e inicia outra da mesma camada na mesma
        geração, e o cancelamento da antiga também chega aqui. O caminho do
        arquivo é único por download e distingue as duas.
        """
        lid, ger, caminho = dados[0], dados[1], dados[2]
        em_curso = self.baixando.get(lid)
        return (self.ativo and ger == self.geracao
                and em_curso is not None and em_curso[0] == caminho)

    def _esquecer(self, tarefa):
        if tarefa in self._tarefas:
            self._tarefas.remove(tarefa)

    def _conferir(self, tarefa, dados):
        """
        Compara a contagem com a do banco. Se a conexão cair no meio, o
        arquivo pode ficar incompleto sem erro, e uma rede faltando trecho
        não pode ser apresentada como completa.
        """
        self._esquecer(tarefa)
        if not self._vigente(dados):
            self._apagar_arquivo(dados[2])
            return
        layer = QgsProject.instance().mapLayer(dados[0])
        if layer is None:
            self._falhou(None, dados, 'camada removida')
            return
        conta = QgsTask.fromFunction(
            'Conferindo ' + layer.name(), contar_no_banco,
            fonte=layer.source(),
            col_upd=None if dados[7] else dados[6],
            retangulo=dados[8],
            on_finished=lambda erro, res=None:
                self._instalar(conta, dados, erro, res))
        self._tarefas.append(conta)
        QgsApplication.taskManager().addTask(conta)

    def _instalar(self, tarefa, dados, erro, res):
        self._esquecer(tarefa)
        lid, _ger, caminho, campos, chave, hora, col_upd, parcial, _ret = dados
        total = res.get('total') if res else None
        max_upd = res.get('max_upd') if res else None
        if not self._vigente(dados):
            self._apagar_arquivo(caminho)
            return
        original = QgsProject.instance().mapLayer(lid)
        if original is None:
            self._falhou(None, dados, 'camada removida')
            return
        if erro is not None or total is None or total < 0:
            self._falhou(None, dados, 'não foi possível conferir a contagem')
            return

        local = QgsVectorLayer(caminho + '|layername=dados',
                               original.name(), 'ogr')
        if not local.isValid():
            self._falhou(None, dados, 'arquivo local inválido')
            return
        baixadas = local.featureCount()
        # Pequena folga: alguém pode ter editado entre o download e a contagem
        if baixadas < total - max(5, int(total * 0.002)):
            del local
            self._falhou(None, dados, 'download incompleto (%d de %d)'
                         % (baixadas, total))
            return

        antiga = self.copias.get(lid)
        if (lid in self.mesclar and antiga and antiga.layer is not None
                and chave and antiga.campos == campos):
            self._mesclar_antigas(antiga, local, chave)
        self.mesclar.discard(lid)

        # Trava no sistema de arquivos, além da trava no QGIS
        os.chmod(caminho, stat.S_IREAD)
        local.setReadOnly(True)
        local.setCrs(original.crs())
        self._copiar_estilo(original, local)
        local.repaintRequested.connect(self._marcar_desatualizado)

        antiga = self.copias.get(lid)
        self.copias[lid] = Copia(local, caminho, campos, chave, hora,
                                 max_upd, col_upd, parcial=parcial)
        self.baixando.pop(lid, None)
        self.sync_pendentes.discard(lid)
        self.falhas.pop(lid, None)
        if parcial and lid not in self.fila_completa:
            self.fila_completa.append(lid)
        self._copiar_selecao(lid)
        self._redesenhar()
        if antiga:
            self._descartar(antiga)
        if not parcial:
            self._salvar_manifesto()
        log('%s%s: %d feições em %.1f s'
            % (original.name(), ' (tela)' if parcial else '',
               local.featureCount(), time.time() - hora))
        self._andar_fila()

    @staticmethod
    def _mesclar_antigas(antiga, local, chave):
        """Copia para o novo GeoPackage as feições antigas que não vieram agora."""
        req_novo = QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry)
        req_novo.setSubsetOfAttributes([chave], local.fields())
        chaves_novas = {str(f[chave]) for f in local.getFeatures(req_novo)}

        campos_dest = local.fields()
        mapa = [(i, campos_dest.at(i).name()) for i in range(campos_dest.count())
                if campos_dest.at(i).name() != '_cache_fid'
                and antiga.layer.fields().indexOf(campos_dest.at(i).name()) >= 0]

        adicionadas = []
        for f in antiga.layer.getFeatures():
            if str(f[chave]) in chaves_novas:
                continue
            nova = QgsFeature(campos_dest)
            nova.setGeometry(f.geometry())
            for idx_dest, nome in mapa:
                nova.setAttribute(idx_dest, f[nome])
            adicionadas.append(nova)

        if adicionadas:
            local.dataProvider().addFeatures(adicionadas)
            local.updateExtents()

    def _falhou(self, tarefa, dados, motivo):
        self._esquecer(tarefa)
        lid, caminho = dados[0], dados[2]
        vigente = self._vigente(dados)
        self._apagar_arquivo(caminho)
        if not vigente:
            return
        self.baixando.pop(lid, None)
        layer = QgsProject.instance().mapLayer(lid)
        nome = layer.name() if layer else lid
        self.falhas[lid] = '%s: %s' % (nome, motivo)
        tem_antiga = lid in self.copias
        self._avisar('%s: %s. %s' % (
            nome, motivo, 'Mantida a cópia anterior.' if tem_antiga
            else 'Segue lendo do banco.'), Qgis.Warning)
        self._andar_fila()

    def _cancelar_downloads(self):
        self.geracao += 1
        self.fila = []
        self.fila_completa = []
        tarefas = [t for _c, t in self.baixando.values()]
        self.baixando = {}
        for t in tarefas:
            try:
                t.cancel()
            except RuntimeError:
                pass

    def _descartar(self, copia, apagar=True):
        caminho = copia.caminho
        self._desligar(copia.layer.repaintRequested, self._marcar_desatualizado)
        copia.layer.deleteLater()
        copia.layer = None
        if apagar:
            # Só depois que o QGIS soltar o arquivo
            QTimer.singleShot(1500, partial(self._apagar_arquivo, caminho))

    def _descartar_copias(self, apagar=True):
        copias, self.copias = list(self.copias.values()), {}
        for c in copias:
            self._descartar(c, apagar=apagar)

    # ------------------------------------------------- estilo e seleção

    def _copiar_estilo(self, origem, destino):
        ctx = QgsReadWriteContext()
        ctx.setPathResolver(QgsProject.instance().pathResolver())
        doc = QDomDocument()
        origem.exportNamedStyle(doc, ctx, ESTILO)
        destino.importNamedStyle(doc, ESTILO)
        for prop in ('variableNames', 'variableValues'):
            valor = origem.customProperty(prop)
            if valor is not None:
                destino.setCustomProperty(prop, valor)

    def _estilo_mudou(self, lid):
        if lid in self.copias:
            self.estilos_pendentes.add(lid)
            self.timer_estilo.start()

    def _sincronizar_estilos(self):
        pendentes, self.estilos_pendentes = self.estilos_pendentes, set()
        antes = self.desatualizado
        for lid in pendentes:
            original = QgsProject.instance().mapLayer(lid)
            copia = self.copias.get(lid)
            if not original or not copia:
                continue
            precisa = campos_do_estilo(original)
            if copia.campos is not None and (
                    precisa is None or not precisa <= copia.campos):
                # O estilo novo usa coluna que não foi baixada
                self._rebaixar(lid)
                continue
            self._copiar_estilo(original, copia.layer)
            copia.layer.triggerRepaint()
        self.desatualizado = antes
        self._mostrar_estado()

    def _rebaixar(self, lid):
        """Descarta a cópia de uma camada e baixa de novo."""
        copia = self.copias.pop(lid, None)
        self.falhas.pop(lid, None)
        # Um download em curso foi iniciado com o filtro/estilo antigo
        em_curso = self.baixando.pop(lid, None)
        if em_curso:
            em_curso[1].cancel()
        self._redesenhar()
        if copia:
            self._descartar(copia)

    def _copiar_selecao(self, lid):
        original = QgsProject.instance().mapLayer(lid)
        copia = self.copias.get(lid)
        if not original or not copia or not copia.chave:
            return
        n = original.selectedFeatureCount()
        if n == 0:
            copia.layer.removeSelection()
            return
        if n > MAX_SELECAO:
            self._avisar('Seleção grande demais para destacar na cópia local.')
            return
        req = QgsFeatureRequest(original.selectedFeatureIds())
        req.setFlags(QgsFeatureRequest.NoGeometry)
        req.setSubsetOfAttributes([copia.chave], original.fields())
        valores = {str(f[copia.chave]) for f in original.getFeatures(req)}
        todos = QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry)
        todos.setSubsetOfAttributes([copia.chave], copia.layer.fields())
        copia.layer.selectByIds(
            [f.id() for f in copia.layer.getFeatures(todos)
             if str(f[copia.chave]) in valores])

    def _marcar_desatualizado(self, *_):
        if self.ativo and self.modo == LOCAL and not self.desatualizado:
            self.desatualizado = True
            self._mostrar_estado()

    # ----------------------------------------------- sinais das camadas

    def _camadas_adicionadas(self, camadas):
        if not self.ativo:
            return
        for layer in camadas:
            lid = layer.id()
            if not eh_postgis(layer) or lid in self.conexoes:
                continue
            pares = [
                (layer.editingStarted, partial(self._edicao_iniciada, lid)),
                (layer.editingStopped, self._edicao_parada),
                (layer.afterCommitChanges, partial(self._edicao_salva, lid)),
                (layer.styleChanged, partial(self._estilo_mudou, lid)),
                (layer.subsetStringChanged, partial(self._rebaixar, lid)),
                (layer.selectionChanged,
                 lambda *_, i=lid: self._copiar_selecao(i)),
            ]
            for sinal, slot in pares:
                sinal.connect(slot)
            self.conexoes[lid] = pares
        if self.modo == LOCAL:
            self._enfileirar_todas()
            self._andar_fila()

    def _soltar_camada(self, lid):
        for sinal, slot in self.conexoes.pop(lid, []):
            self._desligar(sinal, slot)

    def _camadas_removidas(self, ids):
        for lid in ids:
            self._soltar_camada(lid)
            self.falhas.pop(lid, None)
            if lid in self.fila:
                self.fila.remove(lid)
            if lid in self.fila_completa:
                self.fila_completa.remove(lid)
            em_curso = self.baixando.pop(lid, None)
            if em_curso:
                em_curso[1].cancel()
            copia = self.copias.pop(lid, None)
            if copia:
                self.aplicando = True
                try:
                    self.canvas.setLayers([l for l in self.canvas.layers()
                                           if l is not copia.layer])
                finally:
                    self.aplicando = False
                self._descartar(copia)

    def _edicao_iniciada(self, lid):
        layer = QgsProject.instance().mapLayer(lid)
        self.entrar_banco('edição ligada em ' + (layer.name() if layer else lid))

    def _edicao_parada(self, *_):
        if self.ativo and self.modo == BANCO and self.auto_banco:
            QTimer.singleShot(300, self._verificar_volta_auto)

    def _edicao_salva(self, lid):
        self.sujas.add(lid)

    # --------------------------------------------------------- Giswater

    def _ligar_giswater(self):
        """Liga os botões do Giswater (identificados pela propriedade gw_name)."""
        vivos = []
        for item in self.gw_ligados:
            ac, marca, slot = item
            try:
                if ac.property('cache_local') == marca:
                    vivos.append(item)
            except RuntimeError:
                pass  # o Giswater destruiu este botão
        self.gw_ligados = vivos
        for barra in self.iface.mainWindow().findChildren(QToolBar):
            if not barra.property('gw_name'):
                continue
            for ac in barra.actions():
                nome = ac.objectName()
                if (not nome.startswith('Gw') or nome in GW_CONSULTA
                        or ac.property('cache_local')):
                    continue
                marca = id(self)
                ac.setProperty('cache_local', marca)
                slot = partial(self._botao_gw, nome)
                ac.triggered.connect(slot)
                # "pressed" chega antes do clique, portanto antes do Giswater
                botao = barra.widgetForAction(ac)
                if botao is not None and hasattr(botao, 'pressed'):
                    botao.pressed.connect(slot)
                self.gw_ligados.append((ac, marca, slot))
        if self.ativo and self.modo == BANCO and self.auto_banco:
            self._verificar_volta_auto()

    def _desligar_giswater(self):
        for ac, _marca, slot in self.gw_ligados:
            try:
                ac.setProperty('cache_local', None)
                self._desligar(ac.triggered, slot)
                for w in ac.associatedWidgets():
                    if isinstance(w, QToolBar):
                        botao = w.widgetForAction(ac)
                        if botao is not None:
                            self._desligar(botao.pressed, slot)
            except RuntimeError:
                pass
        self.gw_ligados = []

    def _botao_gw(self, nome='', *_):
        self._ultimo_gw = time.monotonic()
        if nome in GW_SELETORES:
            self.seletor_usado = True
            self.entrar_banco('seletor do Giswater aberto')
        else:
            self.gw_usado = True
            self.entrar_banco('ferramenta do Giswater aberta')

    def _ferramenta_trocada(self, nova, anterior=None):
        """Cobre ferramentas de mapa abertas por atalho ou por outro diálogo."""
        if nova is not None:
            tipo = type(nova)
            if (tipo.__module__.split('.')[0] == 'giswater'
                    and tipo.__name__ not in GW_CONSULTA):
                self._ultimo_gw = time.monotonic()
                self.gw_usado = True
                self.entrar_banco('ferramenta do Giswater ativada')
                return
        if (self.ativo and self.modo == BANCO and self.auto_banco
                and anterior is not None
                and type(anterior).__module__.split('.')[0] == 'giswater'):
            QTimer.singleShot(300, self._verificar_volta_auto)

    def _janelas_giswater(self):
        abertas = [w for w in QApplication.topLevelWidgets() if w.isVisible()
                   and type(w).__module__.split('.')[0] == 'giswater']
        for dock in self.iface.mainWindow().findChildren(QDockWidget):
            if not dock.isVisible():
                continue
            w = dock.widget()
            if (dock.objectName() == 'qgis_form_docker'
                    or (w is not None
                        and type(w).__module__.split('.')[0] == 'giswater')):
                abertas.append(dock)
        return abertas

    # ------------------------------------------------------------- modos

    @staticmethod
    def _em_edicao():
        return [l for l in QgsProject.instance().mapLayers().values()
                if isinstance(l, QgsVectorLayer) and l.isEditable()
                and l.providerType() == 'postgres']

    def entrar_banco(self, motivo='', manual=False):
        if not self.ativo or self.modo == BANCO:
            return
        self.modo = BANCO
        self.auto_banco = not manual
        self._cancelar_downloads()
        self._devolver_tela()
        self._mostrar_estado()
        self._avisar('Mapa ligado direto no banco%s.'
                     % (' (%s)' % motivo if motivo else ''))

    def _giswater_em_uso(self):
        if self._em_edicao() or self._janelas_giswater():
            return True
        ferramenta = self.canvas.mapTool()
        if ferramenta is not None:
            tipo = type(ferramenta)
            if (tipo.__module__.split('.')[0] == 'giswater'
                    and tipo.__name__ not in GW_CONSULTA):
                return True
        return False

    def _verificar_volta_auto(self):
        if not self.ativo or self.modo != BANCO or not self.auto_banco:
            return
        if time.monotonic() - self._ultimo_gw < 2.0:
            return
        if not self._giswater_em_uso():
            self.voltar_local(confirmar_gw=False)

    def voltar_local(self, confirmar_gw=True):
        if not self.ativo or self.modo == LOCAL:
            return True
        editando = self._em_edicao()
        if editando:
            self._avisar('Salve ou descarte a edição antes de voltar: '
                         + ', '.join(l.name() for l in editando),
                         Qgis.Warning, 10)
            return False
        if confirmar_gw and self._janelas_giswater():
            resp = QMessageBox.question(
                self.iface.mainWindow(), TITULO,
                'Ainda há janela do Giswater aberta. Voltar mesmo assim?')
            if resp != QMessageBox.StandardButton.Yes:
                return False
        if type(self.canvas.mapTool()).__module__.startswith('giswater'):
            self.iface.actionPan().trigger()
        if self.gw_usado:
            # Ferramenta do Giswater pode alterar tabelas direto via SQL
            self._descartar_copias()
            self.mesclar.clear()
        else:
            for lid in self.sujas:
                copia = self.copias.pop(lid, None)
                if copia:
                    self._descartar(copia)
            if self.seletor_usado:
                excluidas = self._excluidas()
                alvo = [lid for lid, layer in QgsProject.instance().mapLayers().items()
                        if eh_postgis(layer) and lid not in excluidas]
                self.mesclar.update(lid for lid in alvo if lid in self.copias)
                for lid in alvo:
                    if lid not in self.baixando and lid not in self.fila:
                        self.fila.append(lid)
        self.sujas.clear()
        self.auto_banco = False
        self.gw_usado = False
        self.seletor_usado = False
        self.modo = LOCAL
        self.falhas.clear()
        self.desatualizado = False
        self._enfileirar_todas()
        self._aplicar()
        self._mostrar_estado()
        return True

    def alternar(self, *_):
        if self.modo == BANCO:
            self.voltar_local()
        else:
            self.entrar_banco('escolha manual', manual=True)

    def atualizar(self, *_):
        if not self.ativo:
            self.ativar()
            if not self.ativo:
                self._avisar('O projeto não tem camadas PostGIS.', Qgis.Warning)
            return
        if self.modo == BANCO:
            self.canvas.refreshAllLayers()  # já está lendo do banco
            return
        self._cancelar_downloads()
        self.falhas.clear()
        self.desatualizado = False
        # A cópia atual fica na tela até a nova chegar
        excluidas = self._excluidas()
        alvo = [lid for lid, layer in QgsProject.instance().mapLayers().items()
                if eh_postgis(layer) and lid not in excluidas]
        self.sync_pendentes.update(lid for lid in alvo if lid in self.copias)
        self.fila = alvo
        self._redesenhar()

    def limpar_cache_salvo(self):
        """Remove o cache persistente do projeto e baixa tudo novamente."""
        if not self.ativo:
            return
        self._cancelar_downloads()
        self._devolver_tela()
        self._descartar_copias(apagar=True)
        self.sync_pendentes.clear()
        self.falhas.clear()
        self.desatualizado = False
        if self.pasta_persistente and self.pasta:
            self._apagar_arquivo(self._caminho_manifesto())
        self._enfileirar_todas()
        self._redesenhar()

    # ------------------------------------------------------ configuração

    def configurar(self, *_):
        dlg = QDialog(self.iface.mainWindow())
        dlg.setWindowTitle('CacheGiswater')
        caixa = QVBoxLayout(dlg)
        auto = QCheckBox('Ligar sozinho ao abrir projetos PostGIS')
        auto.setChecked(QgsSettings().value(
            'cache_local_mapa/automatico', True, type=bool))
        caixa.addWidget(auto)
        caixa.addWidget(QLabel('Camadas que podem usar a cópia local '
                               '(só são baixadas quando visíveis):'))
        lista = QListWidget()
        excluidas = self._excluidas()
        camadas = [l for l in QgsProject.instance().mapLayers().values()
                   if eh_postgis(l)]
        for l in sorted(camadas, key=lambda x: x.name().lower()):
            item = QListWidgetItem(l.name())
            item.setData(Qt.ItemDataRole.UserRole, l.id())
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked if l.id() in excluidas
                               else Qt.CheckState.Checked)
            lista.addItem(item)
        caixa.addWidget(lista)
        bt_limpar = QPushButton('Limpar cache salvo e baixar tudo de novo')
        bt_limpar.clicked.connect(lambda: (self.limpar_cache_salvo(), dlg.reject()))
        caixa.addWidget(bt_limpar)
        bts = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                               | QDialogButtonBox.StandardButton.Cancel)
        bts.accepted.connect(dlg.accept)
        bts.rejected.connect(dlg.reject)
        caixa.addWidget(bts)
        dlg.resize(420, 460)
        if not dlg.exec():
            return
        QgsSettings().setValue('cache_local_mapa/automatico', auto.isChecked())
        self.definir_excluidas(
            [lista.item(i).data(Qt.ItemDataRole.UserRole) for i in range(lista.count())
             if lista.item(i).checkState() == Qt.CheckState.Unchecked])

    def definir_excluidas(self, ids):
        QgsProject.instance().writeEntry('cache_local_mapa', 'excluidas', ids)
        for lid in ids:
            copia = self.copias.pop(lid, None)
            if copia:
                self._devolver_tela()
                self._descartar(copia)
        if self.ativo and self.modo == LOCAL:
            self._enfileirar_todas()
            self._redesenhar()

# Cache Local do Mapa: plugin QGIS para Giswater

Responder em português do Brasil. Código, comentários e textos de tela também em português.

## Problema

O QGIS consulta o PostGIS a cada zoom ou movimento do mapa. Na Saneago, o servidor do banco é remoto e a latência é alta, então navegar na rede de água pelo Giswater 3.6 fica lento.

## Objetivo

Navegar por uma cópia local temporária e ir ao banco só em gatilhos definidos: abertura do projeto, botão de atualizar e entrada em edição.

## Requisitos do usuário (não negociáveis)

1. **Nenhuma edição pode acontecer na cópia local.** Edição pelo Giswater só direto no PostGIS.
2. Abrir uma ferramenta de edição do Giswater é gatilho para sair da cópia local.
3. Deve haver um botão para atualizar o mapa manualmente.
4. A espera pela latência só é aceitável nos gatilhos, nunca na navegação.

O complemento nativo de edição offline do QGIS foi descartado: ele permite editar a cópia e sincronizar depois, o que viola o requisito 1.

## Estado atual: versão 0.1.1

Arquivos em `cache_local_mapa/`:

| Arquivo | Conteúdo |
|---|---|
| `plugin.py` | Toda a lógica (classe `CacheLocalPlugin`) |
| `__init__.py` | `classFactory` |
| `metadata.txt` | Metadados; QGIS 3.22 a 4.99, `supportsQt6=True`; o e-mail do autor é provisório |
| `icon.svg` | Ícone |

Roteiros de teste, que rodam dentro do QGIS:

- `teste_integracao.py`: rede sintética de 60 mil trechos (Linux, v0.1.0).
- `teste_giswater.py`: banco de exemplo oficial do Giswater 3.6 (`ws_sample`). Configurado por variáveis `CACHE_*` (ver o cabeçalho do arquivo).
- `teste_giswater_botoes.py`: projeto Giswater real, gerado do modelo `ws_master.qgs`, com as barras e os botões reais; precisa de QGIS 3.x. Um vigia fecha janelas modais e registra o que fechou.

## Arquitetura

**A cópia substitui a original só na tela.** O plugin escuta `canvas.layersChanged` e chama `canvas.setLayers()` trocando cada camada PostGIS pela cópia em GeoPackage. A cópia nunca é adicionada ao `QgsProject`.

Motivos, verificados no código do Giswater 3.6.023:

- `tools_qgis.get_visible_layers()` lê a visibilidade pela árvore do projeto. Ocultar as originais quebraria a ferramenta Info.
- `tools_qgis.get_layer_by_tablename()` procura pela tabela na fonte da camada. Trocar a fonte para GeoPackage faria o Giswater deixar de encontrá-la.
- Fora do projeto, a cópia não aparece na árvore, não pode ser ativada e não é salva no `.qgs`.

**Dois modos:**

- `LOCAL`: a tela usa as cópias. Camada ainda sem cópia continua lendo do banco enquanto baixa.
- `BANCO`: a tela usa as originais. Ao entrar, os downloads são cancelados e todas as cópias descartadas.

**Gatilhos para `BANCO`:**

- `editingStarted` de qualquer camada PostGIS;
- botão do Giswater fora da lista `GW_CONSULTA` (ligado em `pressed`, para agir antes do Giswater, e também em `triggered`);
- ferramenta de mapa vinda do módulo `giswater`, por `canvas.mapToolSet`;
- botão "Editar no banco".

Ferramenta `Gw*` desconhecida vai para o banco. Manter esse padrão.

**Volta para `LOCAL`:** manual, recusada se houver camada em edição e com confirmação se houver janela do Giswater aberta. Baixa tudo de novo.

**Download:**

- `QgsVectorFileWriterTask` em segundo plano, até 3 simultâneos (`MAX_SIMULTANEOS`), só das camadas visíveis.
- Baixa apenas a chave primária e os campos usados por simbologia e rótulos.
- Mudança de estilo é sincronizada; se precisar de coluna não baixada, a camada é baixada de novo. Mudança de filtro também.
- `self.geracao` invalida downloads iniciados antes de uma troca de modo ou atualização.
- `baixando[lid]` guarda `(caminho, tarefa)`, e `_vigente` compara o caminho do arquivo, que é único por download. A geração não basta: `_rebaixar` cancela e reinicia a mesma camada na mesma geração. Se a tarefa antiga já estiver gravando, o aviso dela chega depois que a nova começou. Antes da 0.1.1 isso instalava a cópia com o filtro antigo ou derrubava a nova.

**Conferência de contagem:** depois do download, compara com a contagem exata no banco. `contar_no_banco` devolve `{'total': n}`, não o número puro: `QgsTask.fromFunction` só repassa o retorno quando ele é verdadeiro, e antes da 0.1.1 toda camada vazia falhava nessa conferência. É essencial: quando a conexão cai, o QGIS conclui a gravação sem erro. No teste, um arquivo ficou com 4.000 de 50.000 feições. Não remover.

**Travas contra edição:** cópia fora do projeto, `setReadOnly(True)`, arquivo somente leitura no sistema e nenhuma rotina que envie dados da cópia ao banco.

**Arquivos temporários:** ficam em `cache_local_mapa/<uuid>/` no perfil do QGIS, com `QLockFile` por sessão. São apagados ao fechar o projeto; sobras de sessões encerradas saem na abertura seguinte.

## Testado

Ambiente: QGIS 3.34.4 no Linux, PostgreSQL 16 com PostGIS, 60 mil trechos e 50 mil nós, plugin Giswater 3.6.023 carregado. As 29 verificações passaram, entre elas:

- 5 zooms: 15 consultas sem o plugin, 0 com ele;
- a cópia recusa edição, inclusive sem a trava do QGIS;
- edição salva no banco aparece na cópia nova;
- edição iniciada durante um download não traz cópia antiga de volta;
- queda de conexão não instala cópia incompleta;
- projeto salvo não contém referência à cópia.

### v0.1.1: QGIS 4.2 no macOS, banco de exemplo do Giswater

Ambiente: QGIS 4.2.0 (Qt 6.11) no macOS, PostgreSQL 16.16 do Postgres.app (PostGIS 3.4.6, pgRouting 3.5.1) na porta 5433, esquema `ws_sample` montado com o `dbmodel` do Giswater 3.6.020: 261 trechos e 234 nós visíveis em `v_edit_arc` e `v_edit_node`. Resultado: 29 OK, 0 FALHA, entre eles:

- views reais do Giswater: zero consultas no zoom, contagem igual à do banco e edição salva pela view (gatilhos do Giswater);
- filtro trocado com a tarefa antiga já gravando, por meio da view lenta `v_teste_arc_lento` com `pg_sleep(0.005)` por linha. Sem a correção da 0.1.1, o teste falha;
- queda de conexão: a contagem não pôde ser conferida, então as cópias anteriores foram mantidas.

Primeiro download das duas camadas: 0,17 s, com o banco local.

### v0.1.1: QGIS 3.44 LTR no macOS, projeto Giswater real

Ambiente: QGIS 3.44.16 (Qt5), Giswater 3.6.020 carregado de verdade e o mesmo banco. Resultados:

- `teste_giswater.py`: 35 OK, 0 FALHA. Inclui os botões simulados com `GwAction` e a ferramenta real de dividir trecho.
- `teste_giswater_botoes.py`: 47 OK, 0 FALHA. Projeto `ws_master` com 60 camadas, 10 PostGIS visíveis e 8 barras do Giswater:
  - o cache liga sozinho na abertura e as 10 cópias ficam prontas em 2,7 s (banco local);
  - zero consultas espaciais nos zooms;
  - a Info, com as cópias na tela, abre a ficha do Giswater e não tira do modo local;
  - os 36 botões fora de `GW_CONSULTA` vão ao banco antes de o Giswater agir;
  - a volta à cópia local leva 0,4 s.
- O plugin recusa corretamente voltar ao modo local enquanto a ferramenta de Dimensionamento deixa a camada em edição (requisito 1).

Classificação vista no 3.6.020: 5 botões de consulta (Info, Search, LayerStyleChange, Print, ProjectCheck) e 36 que vão ao banco. Entre estes há gerenciadores que talvez só consultem, como DocumentManager, ElementManager, VisitManager, MincutManager e PsectorManager. Ficaram no banco por precaução.

O Giswater 3.6.020 tem três problemas no macOS, contornados **só no teste**:

1. o QGIS 3.44 oficial para macOS não traz `chardet` nem o módulo `sip` de primeiro nível; o teste usa `PYTHONPATH` com `chardet` e um `sip.py` que reexporta `PyQt5.sip`;
2. falta o driver QPSQL do Qt, que o Giswater usa em `QSqlDatabase`; o teste substitui `tools_db.create_qsqldatabase_connection`, então as telas de tabela do Giswater (gerenciadores) dão erro e não foram testadas;
3. `GwTask.run` chama `QAction.setEnabled` fora da thread principal, o que derruba o QGIS no macOS; o teste substitui `GwTask.run`.

O Giswater também recusa conectar sem senha na fonte da camada, mesmo com `trust`. Por isso o projeto de teste leva `password='teste'`.

## Não testado

- Fluxos completos de edição do Giswater, além do clique no botão: inserir nó e trecho clicando no mapa, unir, mincut executado e psector com dados. Os botões foram testados no QGIS 3.44 do macOS (v0.1.1), que precisou dos contornos acima. **O Giswater 3.6 não carrega no QGIS 4** (`from sip import isdeleted`).
- Windows/OSGeo4W, onde o Giswater deve rodar sem contornos.
- Windows. Pontos de atenção: apagar arquivo ainda aberto e `os.chmod`.
- Latência real da rede e tempo do primeiro download.
- QGIS no Linux além do 3.34. No macOS foram testados o 3.44 (com Giswater) e o 4.2 (sem Giswater).

## Limitações conhecidas

- Mudanças de outros usuários só aparecem ao atualizar.
- Mudanças feitas pela Info sem ligar a edição, como abrir ou fechar válvula, podem exigir atualização manual.
- Impressão e layouts leem do banco, pois usam as camadas do projeto.
- Se uma ferramenta do Giswater for reclassificada em outra versão, revisar `GW_CONSULTA`.

## Próximos passos

1. Testar em cópia do projeto, com banco de homologação. Registrar o tempo do primeiro download, o número de camadas visíveis e o tempo ao sair da edição.
2. Testar no Windows, se for o sistema usado.
3. Botões reais do Giswater: o clique foi testado em todos (v0.1.1). Falta testar os fluxos completos (inserir, unir, mincut, psector) no Windows, com o banco de homologação.
4. Se a volta da edição demorar, baixar só o que mudou. Verificar antes se as tabelas têm uma coluna de última alteração confiável e como detectar exclusões, que essa coluna não mostra.
5. Avaliar atualizar só a camada afetada depois de abrir ou fechar válvula pela Info.

Não testar em banco de produção antes de concluir os passos 1 e 3.

## Informações pendentes

- Versão do QGIS e sistema operacional em uso.
- Número de camadas visíveis e tamanho da rede.
- Existência de um banco de homologação.

## Comandos

Consultar o Giswater na versão certa:

```bash
git clone https://github.com/Giswater/giswater_qgis_plugin.git
cd giswater_qgis_plugin && git checkout mv3.6.023 && git submodule update --init libs
```

Gerar o ZIP de instalação, a partir da pasta que contém `cache_local_mapa/`:

```bash
zip -r cache_local_mapa.zip cache_local_mapa -x '*/__pycache__/*'
```

Rodar o teste. Antes, ajustar no roteiro os caminhos (`/home/teste`, log do PostgreSQL) e a conexão; ele espera o banco `redes`, o esquema `ws` e `log_statement = 'all'`:

```bash
qgis --nologo --noversioncheck --code teste_integracao.py
```

O roteiro altera dados e derruba conexões do banco. Usar somente em um banco descartável.

Teste com o banco de exemplo do Giswater no macOS. O montador e o lançador ficam fora do repositório; o perfil de teste precisa de `python/plugins/cache_local_mapa`, um link para este repositório:

```bash
CACHE_PSQL=/Applications/Postgres.app/Contents/Versions/16/bin/psql CACHE_SAIDA=/caminho/saida /Applications/QGIS-final-4_2_0.app/Contents/MacOS/QGIS-final-4_2_0 --nologo --noversioncheck --profiles-path /caminho/perfis --code teste_giswater.py
```

Uma janela de erro modal trava o `--code`. Por isso `teste_giswater.py` desvia `qgis.utils.showException` para o arquivo de resultado.

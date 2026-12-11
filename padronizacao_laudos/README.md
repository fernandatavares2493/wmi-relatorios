# Padronização de laudos (Autolac)

Ajusta de uma vez os modelos de laudo (`MODELO_LAUDO`) de um cliente para um
padrão visual definido num **perfil**. Nasceu da padronização do HEMATO
(dez/2026). Com o perfil `lip_hemato`, gera exatamente o mesmo resultado que
foi aplicado lá.

Nunca se conecta ao banco do cliente: lê um XML exportado pelo SSMS e devolve
scripts SQL para rodar no SSMS.

Onde fica cada parte:
- `backend/padroniza_laudos.py`: o motor (também roda por linha de comando);
- `backend/laudos_padrao.py`: a API da tela "Padronizar laudos" no portal;
- `backend/perfis_laudo/*.json`: os padrões prontos que aparecem na tela.

## Pelo portal: botão "🧾 Padronizar laudos" (só para a equipe WMI)

1. **Modelos do cliente.**
   - No SSMS do cliente, deixe XML data = Unlimited (Tools > Options > Query
     Results > SQL Server > Results to Grid).
   - Rode a consulta que a tela mostra, clique no link do resultado e salve como .xml.
   - Na tela, informe o nome do cliente e envie o arquivo.
2. **Padrão do laudo.** Escolha um padrão pronto, copie o padrão de um exame
   que o cliente já gosta (ex.: LIP) ou de um .rtf, e ajuste no formulário.
   - A aba **Amostra** mostra um laudo de exemplo.
   - A aba **Exame do cliente** mostra o antes e depois de qualquer exame.
   - **Salvar .json** guarda o padrão para usar de novo.
3. **Aplicar em todos.**
   - **Analisar todos** mostra quantos layouts mudam e a lista dos que ficam
     para ajuste manual, com o motivo.
   - **Baixar pacote (.zip)** traz os scripts BACKUP, APLICAR e DESFAZER, a
     lista de revisão manual (.csv), o perfil e as prévias em .rtf.
4. No SSMS do cliente, rode o **BACKUP** e em seguida o **APLICAR**. Para
   voltar atrás, rode o **DESFAZER**.

## Por linha de comando (pasta `backend`)

```
python padroniza_laudos.py --extrair-perfil --xml modelos_x.xml --exame LIP --saida perfis_laudo/x.json
python padroniza_laudos.py --amostra --perfil perfis_laudo/x.json
python padroniza_laudos.py --xml modelos_x.xml --perfil perfis_laudo/x.json --cliente X
```

## O que o perfil define

| Campo | O que é |
|---|---|
| `fonte` | Fonte do laudo inteiro |
| `titulo` | `tamanho` (pt) e `negrito` |
| `cabecalho` | Data Coleta / Material / Método, sempre um por linha: `tamanho`, `rotulo_negrito`, `valor_negrito`, `ordem` e `rotulos` |
| `resultado` | `tamanho` e negrito do nome, do resultado e da unidade |
| `anteriores` | `tamanho` e `tabulacoes` (posições em twips; 1 cm = 567) dos resultados anteriores |
| `referencia` | `tamanho`, `rotulo`, `rotulo_negrito` e `posicao` (`abaixo` ou `ao_lado`) |
| `observacao` | `tamanho` |
| `linha_em_branco` | Tamanho das linhas em branco (controla o espaçamento) |

Um campo que faltar no perfil fica com o valor do padrão LIP.

## O que fica de fora

Laudos com formato próprio não são alterados e vão para a lista de ajuste
manual: urina, hemograma, culturas, curvas glicêmicas, exames com vários
resultados em lista ou tabela, resultado em texto fixo e notas no meio do
laudo. No HEMATO, isso foi cerca de 28% dos layouts com conteúdo.

## Limitações conhecidas

- As sessões ficam na memória do backend por até 4 horas. Se o container
  reiniciar, é só enviar o XML de novo.
- A prévia na tela é uma aproximação. A conferência final é imprimir alguns
  laudos no Autolac depois de aplicar.

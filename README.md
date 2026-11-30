# Painel Web de Produção Prometal V3.3

Painel web somente leitura para visualização das programações de produção.

## Novidades desta versão

- Dashboard PCP disponível na tela principal.
- Snapshot automático todos os dias às 06:00, executado pelo próprio processo do painel.
- Cada dia é salvo separadamente e nunca sobrescrito.
- Dashboard permite selecionar data, setor e máquina.
- Comparação entre o snapshot das 06h e a programação atual.
- Exibição de saldo às 06h, saldo atual e variação do saldo.
- Detalhamento por OP, código, cliente e descrição.
- Os arquivos XLSM continuam somente leitura; macros e vínculos externos não são executados.

## Histórico diário

Os snapshots são salvos em:

```
\\192.168.0.248\dados\PUBLICO\PCP\1- PROGRAMAÇÃO GERAL FÁBRICA\1 - ESTAMPARIA - PESADA - AUTO - LEVE\Produção\AAAA-MM-DD\<Grupo>\<Máquina>.csv
```

Exemplo:

```
...\Produção\2026-09-16\Produção Leve\MQPRN0019.csv
```

O sistema não sobrescreve um snapshot que já exista. Se a rotina for executada novamente no mesmo dia, o arquivo existente é preservado.

## Horário do snapshot

O próprio `app.py` inicia uma thread de agendamento e dispara a rotina às 06:00. Como o painel já está configurado como serviço do Windows, não é necessário manter uma janela CMD aberta nem criar uma tarefa separada no Agendador de Tarefas.

A conta utilizada pelo serviço deve ter acesso de leitura aos XLSM e de gravação na pasta de destino dos snapshots.

## Dashboard PCP

Na tela inicial, o botão **Dashboard PCP** abre o histórico.

O painel permite:

- selecionar a data do snapshot;
- selecionar um setor ou todos;
- selecionar uma máquina ou todas;
- visualizar totais;
- clicar em uma máquina para abrir o detalhamento.

### Importante sobre a comparação

As planilhas disponíveis para o painel possuem o campo `SALDO`, mas não possuem um campo explícito de "produção realizada". Por isso, o Dashboard apresenta a **variação de SALDO** entre as duas fotografias.

- Variação positiva: o saldo diminuiu.
- Variação negativa: o saldo aumentou.
- Sem alteração: o saldo permaneceu igual.
- Nova na programação: existe atualmente, mas não estava no snapshot.
- Não encontrado atual: estava no snapshot, mas não foi localizado na programação atual.

Uma redução de saldo pode indicar avanço da produção, mas não deve ser interpretada automaticamente como confirmação da quantidade física produzida quando o PCP também altera a programação.

## Execução

O servidor usa:

```
http://0.0.0.0:8088
```

Acesso local:

```
http://localhost:8088
```

Exemplo de terminal:

```
http://IP-DO-SERVIDOR:8088/leve/MQPRN0036
```


## Acesso ao Dashboard PCP

O botão **Dashboard PCP** é protegido por usuário e senha. A tela de produção continua pública para os operadores. As APIs `/api/dashboard` e `/api/dashboard/dates` também exigem sessão autenticada.

Credenciais iniciais desta versão para validação:
- Usuário: `pcp`
- Senha: `Prometal@2026`

Para trocar as credenciais, execute `CONFIGURAR_ACESSO_PCP.bat` e depois reinicie o serviço do painel. A senha é armazenada como hash PBKDF2-SHA256 no `config.json`, não em texto puro.

A sessão do Dashboard expira após 8 horas e pode ser encerrada pelo botão **Sair**.


### Produção Pesada com dois arquivos
A Produção Pesada utiliza dois XLSM: PROG_PESADA_14_17_18_29_35 - REV 2.xlsm e PROG_PESADA_34_49_52_53_56_57_58 - REV1.xlsm. O painel une as 12 máquinas e localiza cada aba no arquivo correspondente. O snapshot diário também captura as 12 máquinas.


### Produção Guilhotina

A Produção Guilhotina usa o arquivo `PROG_GUILHOTINA_2_3 - REV 4.xlsm` e a máquina/aba `MQGUI`. Ela participa da tela de produção, do snapshot diário das 06h e do Dashboard PCP.

# Dev Environment Control Center

Aplicacao desktop simples para Windows feita em Python/Tkinter para controlar e monitorar ambiente local de desenvolvimento.

## Funcionalidades

- Dashboard com status de Docker, WSL e Ollama.
- Atualizacao quase em tempo real, com ciclo continuo de 1 segundo e refresh imediato apos acoes.
- Listagem de containers Docker em execucao e parados via `docker ps -a`.
- Listagem de distros WSL.
- Listagem de modelos Ollama instalados e em execucao.
- Botoes Start, Stop e Restart por servico.
- Botoes globais Start All, Stop All e Restart All.
- Acoes usam fila controlada. `Start All` segue WSL -> Docker -> Ollama; `Stop All` segue Ollama -> Docker -> WSL.
- Botao global `ATUALIZAR STATUS` para forcar leitura imediata de todos os servicos.
- Botao `ALL SERVICES` para abrir uma lista de todos os servicos do Windows, semelhante ao `services.msc`, com busca e Start/Stop/Restart.
- Interface escura com cards, indicador visual de status e rodape com ultima atualizacao.
- Campo para baixar modelos com `ollama pull`.
- Chat local com Ollama: recarrega modelos disponiveis, permite selecionar um modelo e conversar pela API local.
- Terminal/log simples para executar comandos PowerShell.
- Instancia unica: se o executavel ja estiver aberto, uma segunda abertura encerra automaticamente.
- Monitoramento sem abrir janelas visiveis de PowerShell em loop.
- Execucao elevada: o app solicita Administrador automaticamente para controlar servicos do Windows.
- Startup do Windows: o app se registra em `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`.
- Startup Guard: quando iniciado pelo Windows com `--startup`, executa `Stop All` automaticamente para impedir Docker/WSL/Ollama de ficarem ativos apos o boot.

## Requisitos

- Windows 10 ou 11.
- Python 3.10 ou superior.
- Docker Desktop, WSL e Ollama instalados conforme o uso desejado.

O app nao exige bibliotecas externas para rodar, pois usa apenas a biblioteca padrao do Python. O `requirements.txt` inclui o PyInstaller para gerar o `.exe`.

## Instalar Pacotes

```powershell
python -m pip install -r requirements.txt
```

## Executar

No PowerShell:

```powershell
python .\main.py
```

Ou execute:

```powershell
.\run.bat
```

Ao abrir, o Windows pode exibir o prompt UAC. Aceite para permitir Start/Stop/Restart de servicos.

Na primeira execucao, o app registra a inicializacao automatica do Windows para o usuario atual.

## Simular Execucao

Para validar a logica principal sem abrir a janela:

```powershell
python .\main.py --simulate
```

## Gerar EXE

Instale o PyInstaller:

```powershell
python -m pip install -r requirements.txt
```

Gere o executavel:

```powershell
pyinstaller --noconfirm --onefile --windowed --uac-admin --name DevControlCenter main.py
```

O arquivo sera criado em:

```text
dist\DevControlCenter.exe
```

Ou execute:

```powershell
.\build_exe.bat
```

O script fecha uma instancia aberta de `DevControlCenter.exe` antes do build e usa `--clean` para evitar cache antigo do PyInstaller.

## Observacoes

As acoes de servico exigem permissao de Administrador. Depois de alterar o codigo, gere novamente o `.exe` com `.\build_exe.bat`; builds antigos nao possuem as correcoes de UAC.

O Ollama pode nao existir como servico do Windows. Nesse caso, o app tenta iniciar com `ollama serve` e parar pelo processo `ollama`.

O status do Docker usa o engine real (`docker info`/`docker ps -a`) como fonte principal. Assim, se o Docker Desktop estiver funcionando mesmo com o servico Windows parado, o card aparece como `RUNNING`.

O Start do Docker abre o Docker Desktop e aguarda o engine responder. O Stop para containers em execucao, encerra processos do Docker Desktop e termina as distros WSL internas `docker-desktop` e `docker-desktop-data`.

O `Stop All` nao interrompe mais a cadeia depois do Ollama; ele executa comandos separados em fila na ordem Ollama -> Docker -> WSL. O status do WSL considera as distros em execucao, nao apenas o servico `LxssManager`, que pode continuar ativo mesmo apos `wsl --shutdown`.

A saida do `wsl.exe` e normalizada para remover caracteres nulos. Isso evita falso status parado/rodando em algumas instalacoes do Windows.

O painel `ALL SERVICES` lista os servicos do Windows via `Get-Service`, com nome, nome exibido, status e tipo de inicializacao. As acoes Start/Stop/Restart exigem permissao elevada e usam o mesmo log do painel principal.

O status do Ollama usa a API local `http://127.0.0.1:11434` e o CLI `ollama`. Se o executavel nao estiver no PATH, o app tambem procura em `%LOCALAPPDATA%\Programs\Ollama\ollama.exe`.

O Start do Ollama aguarda a API local responder. O Stop encerra servico/processos locais e confirma que a API saiu do ar.

O chat Ollama usa `http://127.0.0.1:11434/api/chat`. Use `Recarregar Modelos`, selecione o modelo desejado e clique em `Iniciar Chat`. Se houver varios modelos instalados, eles aparecem na lista de selecao.

Quando iniciado automaticamente pelo Windows, o comando registrado inclui `--startup`. Nesse modo o app carrega e executa `Startup Guard: Stop All`, parando Ollama, Docker e WSL logo apos o login. A abertura manual do app nao executa esse Stop All automatico.

Se aparecer `Acesso negado`, feche todas as janelas antigas do app, gere novamente o `.exe` e abra `dist\DevControlCenter.exe` aceitando o prompt UAC.

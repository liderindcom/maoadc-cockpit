# Guia Passo a Passo: Configuração de Shell de Login SSH Restrito (Codex-Only)

Este documento descreve a arquitetura e os passos práticos utilizados para criar um ambiente SSH restrito para o usuário `luani` no servidor Leonor (VPS1). O objetivo deste design é garantir que, ao logar via terminal (SSH), o usuário seja recebido diretamente pelo assistente **Codex** em modo interativo (TUI), sendo deslogado imediatamente caso encerre o assistente ou pressione `Ctrl+C`.

---

## 🎯 Arquitetura & Objetivos
1. **Segregação de privilégios (Camada 1):** O usuário não-root deve executar o Codex sem precisar de acesso privilegiado do `sudo` ou de leitura na pasta pessoal `/root`.
2. **Forçamento de execução (Fail-Closed):** O login do usuário deve iniciar o assistente na hora, sem fornecer um prompt de comando tradicional (`bash` ou `sh`).
3. **Desconexão Instantânea:** Se o Codex finalizar, for interrompido ou quebrar, a sessão SSH deve ser terminada na hora.

---

## 🛠️ Passo a Passo para Implantação

### Passo 1: Tornar o Codex Standalone Disponível Globalmente
No Leonor, o executável e pacotes do Codex residem em `/root` (com permissão `700`, inacessível a outros usuários). Para permitir o acesso do usuário dev, movemos o executável para uma pasta pública:

```bash
# 1. Copiar o pacote standalone para um diretório público (/opt)
cp -r /root/.codex/packages/standalone/current/ /opt/codex/

# 2. Conceder permissões globais de leitura e execução
chmod -R 755 /opt/codex/

# 3. Criar o link simbólico na pasta global de binários do sistema ($PATH)
ln -sf /opt/codex/bin/codex /usr/local/bin/codex
```

*Verificação de teste:* `sudo -u luani /usr/local/bin/codex --help` deve retornar o painel de ajuda do Codex sem erros de permissão de caminho.

---

### Passo 2: Criar o Script de Shell de Login Restrito
Escrevemos o script de login responsável por carregar o ambiente, as chaves de API, mudar o diretório padrão e invocar o Codex de forma blindada:

Crie o arquivo em `/usr/local/bin/luani-login-shell`:

```bash
#!/bin/bash
# Shell restrito que força a execução exclusiva do Codex.
# Qualquer interrupção ou saída desloga o usuário imediatamente.

# Impedir interrupções do wrapper
trap 'exit 0' SIGINT SIGTERM SIGHUP

# Carregar chaves de API dela
if [ -f /home/luani/.env_credentials ]; then
    source /home/luani/.env_credentials
fi

# Exportar identidade e ambiente
export TERMINAL_USER="luani"
export USER="luani"
export HOME="/home/luani"
export SHELL="/usr/local/bin/luani-login-shell"

# Iniciar sempre no seu diretório de trabalho dedicado (Workspace)
cd /srv/luani 2>/dev/null || cd /home/luani

# Limpar tela e exibir boas-vindas
clear
echo "=========================================================="
echo "          Bem-vinda ao Codex (Workspace Dev)              "
echo "=========================================================="
echo "Carregando o seu assistente pessoal..."
echo ""

# Executar o Codex interativo
/usr/local/bin/codex

# Sair do SSH imediatamente ao fechar o Codex (sem cair no bash)
echo ""
echo "Sessão finalizada. Desconectando..."
sleep 1
exit 0
```

Torne o script executável:
```bash
chmod +x /usr/local/bin/luani-login-shell
```

---

### Passo 3: Registrar e Ativar a Shell no Sistema Operacional
O Linux impede que chaves SSH usem shells não registradas como "seguras" no sistema por segurança PAM. Devemos cadastrá-la:

```bash
# 1. Registrar o caminho da shell no arquivo oficial do SO
echo "/usr/local/bin/luani-login-shell" >> /etc/shells

# 2. Alterar a shell padrão do usuário no /etc/passwd
chsh -s /usr/local/bin/luani-login-shell luani
```

*Verificação de teste:* Execute `grep -i luani /etc/passwd`. Ele deve terminar com `/usr/local/bin/luani-login-shell`.

---

### Passo 4: Ajustar as Permissões SSH (sshd_config)
Caso precise habilitar ou restringir métodos de conexão (como forçar chaves públicas ou senhas), edite o arquivo `/etc/ssh/sshd_config` e adicione ou ajuste o bloco de usuário:

```text
Match User luani
    PubkeyAuthentication yes
    PasswordAuthentication yes
```

Garanta que as permissões de SSH do usuário estejam estritas (do contrário, o SSH rejeitará a chave por segurança de escrita cruzada):
```bash
chmod 700 /home/luani/.ssh
chmod 600 /home/luani/.ssh/authorized_keys
chown -R luani:luani /home/luani/.ssh
```

Recarregue o serviço de SSH:
```bash
systemctl reload ssh
```

---

## ⚠️ Adaptações para Outros Ambientes (O que muda lá?)

Ao replicar esse sistema em outros servidores ou VPSs, observe as seguintes variações potenciais:

1. **Localização de Binários e Dependências:**
   * Dependendo de como o Codex/IA estiver instalado (Node.js global, standalone ou Docker), o caminho `/usr/local/bin/codex` pode precisar de caminhos diferentes ou variáveis como `PATH` e `NODE_ENV` exportadas no início da shell.
2. **Caminhos de Workspace:**
   * Garanta que os diretórios `/srv/luani` (ou correspondentes) existam e que as permissões de escrita POSIX (`chmod`/`chown`) ou ACLs (`setfacl`) estejam corretamente atribuídas para o UID dela naquele ambiente.
3. **Identidade do Usuário (UID/GID):**
   * Em outros servidores, o UID do usuário `luani` pode diferir de `1001`. Os donos de arquivos e permissões devem ser ajustados dinamicamente para os UIDs daquela VPS.
4. **Variáveis de Ambiente de IA:**
   * O arquivo `.env_credentials` do outro ambiente deve conter as respectivas variáveis requeridas pelas IAs locais daquela VPS.

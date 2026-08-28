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

# Iniciar sempre no workspace dela
cd /srv/luani 2>/dev/null || cd /home/luani

# Limpar tela e exibir tela de boas-vindas
clear
echo "=========================================================="
echo "          Bem-vinda ao Codex (Workspace Dev)              "
echo "=========================================================="
echo "Carregando o seu assistente pessoal..."
echo ""

# Executar o Codex interativo
/usr/local/bin/codex

# Sair do SSH imediatamente ao fechar o Codex
echo ""
echo "Sessão finalizada. Desconectando..."
sleep 1
exit 0

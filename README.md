# Storage Check

Extensão independente para o Proxmox VE 9 que adia a partida automática de VMs e containers quando seus discos ou volumes dependem de armazenamento indisponível. O pacote usa a configuração **Start at boot** de cada guest, consulta os storages pelo Proxmox e inicia os guests pendentes quando suas dependências voltam a ficar acessíveis.

Por exemplo, com o TrueNAS indisponível, uma VM que usa apenas `local-lvm` pode iniciar no primeiro teste bem-sucedido. VMs que usam o NFS do TrueNAS ficam na fila, inclusive quando combinam discos NFS e locais. Com a configuração padrão, o NFS precisa passar nas verificações durante pelo menos 60 segundos antes que a fila seja liberada. Guests com **Start at boot** desabilitado permanecem fora da fila.

## Instalação e atualização

Use um host Proxmox VE 9 e instale em cada node que deve gerenciar sua fila de boot. Em um cluster, a configuração é compartilhada pelo `pmxcfs`. A instalação e as atualizações recarregam o systemd e reiniciam os serviços de API e web quando ativos. Com a política local do Debian permitindo, o monitoramento começa na instalação. A primeira fila é criada no próximo boot do node. Uma atualização do pacote durante o mesmo boot mantém o estado da fila.

Em um node com Debian 13 (Trixie) e Proxmox VE 9, execute como root após a primeira publicação do repositório.

```bash
apt install curl
curl -fsSL https://packages.infcraft.net/install.sh | bash
apt install proxmox-storage-dependencies
```

O instalador configura o repositório assinado e atualiza a lista de pacotes. Uma instalação anterior pode adicionar o repositório com o mesmo comando e atualizar pelo APT ou pela aba **Updates** do node. O identificador Debian permanece `proxmox-storage-dependencies`, de modo que as versões anteriores recebem a atualização com as configurações e o estado existentes. [Implantação e assinatura do repositório APT](docs/apt-repository.md)

Para instalar um `.deb` local, use o comando abaixo no diretório do arquivo.

```bash
apt install ./proxmox-storage-dependencies.deb
```

Atualize a página do Proxmox depois da instalação ou atualização. Use **Datacenter → Storage Check** para definir a política do cluster e **Node → Storage Check** para ver a fila, disponibilidade dos storages, tempos de espera, histórico e ajustes do node.

O pacote instala um drop-in do systemd para o autostart e usa dois pontos de integração na API e na interface web. A instalação valida os arquivos do Proxmox antes de aplicar as integrações. Consulte a saída do `apt` se o instalador indicar que algum ponto de integração permaneceu inativo após uma atualização ou personalização local. [Arquitetura e ciclo de atualização](docs/architecture.md)

## Configuração

As preferências são persistidas em `/etc/pve/priv/proxmox-storage-dependencies.json`. Configure pelo painel para usar a validação de dados e o bloqueio de concorrência. O exemplo abaixo do projeto mostra a estrutura do arquivo. [Exemplo de configuração](config.example.json)

| Campo | Padrão | Efeito |
| --- | --- | --- |
| `enabled` | `true` | Ativa o agendador. Com `false`, o próximo boot usa o autostart nativo. Durante um boot gerenciado, desativar pausa novos disparos. |
| `stableSeconds` | `60` | Tempo mínimo de sucesso contínuo para storages remotos e storages que acabaram de se recuperar. |
| `intervalSeconds` | `10` | Intervalo entre as verificações, em segundos. |
| `checkTimeout` | `5` | Limite individual das verificações, em segundos. |
| `checkVolumes` | `true` | Além do storage, verifica os volumes usados por cada guest. |
| `requireQuorum` | `true` | Mantém a fila em espera sem quorum. As operações nativas continuam sujeitas às verificações do próprio Proxmox. |
| `startupDelay` | `0` | Atraso adicional do agendador, em segundos, depois do atraso nativo do node. |
| `maxParallelStarts` | `1` | Número máximo de tasks de início simultâneas. |
| `nvmeIoQueues` | `0` | Número de filas de I/O por controlador NVMe-oF TCP. Use `0` para desativar o ajuste. |
| `guestDependencies` | `{}` | Dependências opcionais entre guests do mesmo node. Exemplo de formato `{"104":[101]}`. |

No painel de um node, omita os campos que devem herdar a configuração global. Ao definir `guestDependencies` no node, a definição inteira substitui o mapa global. Dependências de discos e volumes são descobertas automaticamente, inclusive para guests sem dependências explícitas entre si.

Para aplicar `--nr-io-queues=4`, preencha **NVMe-oF I/O queues (0 = default)** com `4` em **Storage Check → Configurações**. Em clusters, atualize o Storage Check em todos os nodes antes de salvar esse campo. O pacote ajusta `/usr/share/perl5/PVE/NVMeOF.pm` no próximo ciclo do serviço e reaplica o valor após atualizações que substituem o arquivo. O ajuste vale para novas conexões iniciadas por processos que carregaram a versão atualizada do módulo. Consulte `journalctl -u proxmox-storage-dependencies.service` se o layout do módulo mudar e o ajuste deixar de ser aplicado.

O agendador usa a prioridade `Startup/Shutdown order` e o atraso `Startup delay` configurados no Proxmox. Guests já em execução podem satisfazer dependências. Uma dependência explícita de guest exige que o guest esteja em execução. Se estiver fora do autostart, ele precisa ser iniciado por seu operador ou pelo HA. Cada guest iniciado ou observado em execução é registrado para o boot atual. Se ele for desligado depois, o agendador de boot deixa esse desligamento em vigor.

## Operação

```bash
systemctl status proxmox-storage-dependencies.service
journalctl -u pve-guests.service -u proxmox-storage-dependencies.service -b
pvesh get /nodes/localhost/storage-dependencies/status --output-format json-pretty
```

O agendador governa somente o autostart nativo do node. Os controles manuais de partida e o Proxmox HA mantêm sua autonomia. O agendador respeita os locks de backup, migração e demais locks do guest. Se um lock de backup antigo continuar impedindo a partida, confirme no Proxmox que a tarefa terminou antes de removê-lo pelos mecanismos nativos.

O estado da fila e das sondas é local ao node e dura até o fim do boot. O histórico recente é mantido localmente em `/var/lib/proxmox-storage-dependencies/`. Uma partição de rede pode ocorrer durante ou após uma verificação bem-sucedida. Uma falha devolvida pela task nativa é registrada e a fila reavalia a partida conforme a política de tentativas.

## Desinstalação

```bash
apt remove proxmox-storage-dependencies
```

O pacote para o agendador e retira as integrações que instalou. O próximo boot retoma o autostart nativo. `apt remove` preserva as preferências e o histórico. O `apt purge` limpa o histórico e os backups locais do pacote. A configuração do `pmxcfs` é preservada porque pode continuar em uso em outros nodes.

## Compilação e testes

O build usa Python 3.11 ou superior. Em Linux, use `make test` e `make deb`. A suíte usa `prove`, fornecido pelo Perl, e executa os testes do parser nativo quando os módulos Proxmox estão instalados. O pacote resultante fica em `dist/proxmox-storage-dependencies.deb`. Também é possível compilar diretamente em Windows com `python tools/build_deb.py`.

```bash
make test
make deb
dpkg-deb --info dist/proxmox-storage-dependencies.deb
dpkg-deb --contents dist/proxmox-storage-dependencies.deb
```

Para testar os arquivos originais de uma versão específica, forneça o `.deb` oficial de `pve-manager` em `PVE_MANAGER_DEBS`. Use `:` para passar mais de um arquivo. O teste extrai os arquivos em um diretório temporário e verifica os pontos de integração e a reversão.

O teste de navegação em Chromium usa `PVE_TEST_BROWSER` para localizar o executável e `PVE_TEST_WEB_ASSETS` para localizar os arquivos oficiais `ext-all.js`, `charts.js`, `proxmoxlib.js` e `pvemanagerlib.js`. Com essas variáveis, `python3 -m unittest discover -s web -v` abre os painéis nativos de Datacenter e Node e seleciona **Storage Check** em ambos.

O roteiro de validação em laboratório cobre a partida de um guest local durante a indisponibilidade do NFS, recuperação, HA, permissões, upgrade e desinstalação. [Arquitetura e validação](docs/architecture.md)

[Licença MIT](LICENSE)

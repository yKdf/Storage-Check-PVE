# Arquitetura e decisões técnicas

## Autostart no Proxmox VE 9

Na unidade distribuída pelo Proxmox, `pve-guests.service` executa a rotina de atraso do node em `ExecStartPre` e usa `pvesh` para rodar a operação `startall` no boot. O desligamento vem de comandos `ExecStop` separados. O pacote instala um drop-in que substitui `ExecStart` e conserva o fragmento do fornecedor. O instalador só aplica o drop-in quando reconhece a unidade e nenhuma outra alteração de `ExecStart` compete com ele. Os scripts de atualização reavaliam essa condição. [Unidade oficial pve-guests.service](https://github.com/proxmox/pve-manager/blob/master/services/pve-guests.service)

`startall` aguarda quorum, seleciona guests `onboot`, classifica por ordem e VMID, inicia por APIs de QEMU e LXC e aplica atrasos. A lista opcional `vms` filtra o lote, mas a implementação tem tratamento especial de HA quando o chamador seleciona explicitamente os VMIDs. O pacote usa inventário e APIs individuais para revalidar cada guest e excluir recursos HA. A lógica própria mantém o restante do host em funcionamento enquanto a fila aguarda os storages. [Implementação oficial de startall](https://github.com/proxmox/pve-manager/blob/master/PVE/API2/Nodes.pm) · [Manual de administração dos nodes](https://github.com/proxmox/pve-docs/blob/master/pvenode.adoc)

O wrapper recebe o modo efetivo da configuração. Em modo gerenciado, grava um marcador em `/run` e termina. A unidade do agendador inicia depois de `pve-guests.service`, e o systemd para o agendador antes do desligamento nativo do Proxmox. No modo desativado, o wrapper devolve o controle ao `pvesh` nativo. Em caso de falha ao carregar a configuração ou provisionar a fila, o wrapper registra o erro no journal, deixa os guests pendentes e libera a inicialização do host. O autostart nativo `ExecStartPre` conserva o atraso configurado em **Node Options**.

### Seleção e fila

1. O agendador registra o conjunto de candidatos `onboot` do node no começo do boot e mantém a fila em `/run` para reinicializações do processo. Revalida localização, configuração, execução e propriedade HA antes de despachar.
2. A ordem nativa classifica os guests aptos. Um guest bloqueado por seu storage pode ser ultrapassado por outro apto, inclusive uma VM local que fornece o storage. Dependências explícitas entre guests mantêm o sucessor em espera até que o predecessor esteja em execução. A configuração rejeita ciclos.
3. O agendador respeita o atraso posterior a cada partida e o limite de tasks paralelas. A ordem de grupos considera as tasks já iniciadas. Não há uma checagem genérica de prontidão da aplicação dentro do guest. Um NAS dentro de uma VM tem sua prontidão avaliada pelo próprio storage.
4. Bloqueio local e a task nativa identificada por UPID evitam disparos concorrentes. Depois de uma falha, o agendador usa retentativas com espera crescente. A partida bem-sucedida, ou a observação de que o guest já está rodando, conclui a participação dele no boot.

Uma task nativa de partida que fica presa depois de ser aceita continua sob controle do Proxmox. Ela mantém seu slot e seu UPID visíveis até o Proxmox registrar o resultado. O limite de tempo das sondas vale para as verificações do pacote.

Em boot gerenciado, locks nativos de guest permanecem ativos. No boot nativo, o próprio `startall` executa a lógica padrão de remoção de locks antigos de backup. A opção `requireQuorum` rege a política da fila. As APIs individuais do Proxmox continuam autorizando ou recusando operações de partida segundo as regras nativas de quorum, HA e locking. [Quorum e cold start do cluster](https://github.com/proxmox/pve-docs/blob/master/pvecm.adoc)

## Sondas de storage

O inventário lê as configurações e obtém referências dos parsers nativos de QEMU e LXC. A sondagem combina disponibilidade do plugin, estado e verificações por volume. O contexto é o node que executará a partida, pois um storage compartilhado pode estar acessível em apenas parte do cluster. [Biblioteca de storage do Proxmox](https://github.com/proxmox/pve-storage/blob/master/src/PVE/Storage.pm) · [Plugins oficiais de storage](https://github.com/proxmox/pve-storage/tree/master/src/PVE/Storage)

As sondas são executadas fora do processo do agendador com limite por tentativa, unidades transitórias do systemd e controle de concorrência. Em NFS com mount `hard`, uma chamada pode permanecer em estado `D` no kernel após `SIGKILL`. Uma sonda substituta só é permitida depois que o cgroup da anterior esvaziar. O serviço usa cgroup v2 e limita a slice das sondas a 256 tasks, com até 16 verificações agendadas em paralelo. Cada resultado pode liberar seus guests antes que as demais sondas terminem.

O período de estabilidade é contado a partir do primeiro resultado acessível, com amostras novas ao longo do período. Storages locais acessíveis na primeira amostra podem liberar a partida de uma VM provedora de storage de imediato. Uma falha observada reinicia a janela de estabilidade. A confirmação amostral é limitada ao que o plugin e o backend conseguem verificar naquele momento. O pacote não grava nos discos dos guests como teste de integridade.

| Storage | Sonda de volume |
| --- | --- |
| Diretório, NFS, CIFS, Btrfs e CephFS | Resolução de caminho nativa, leitura de arquivo ou listagem de diretório. Os volumes-base conhecidos também são verificados. |
| ZFS local | Metadados do dataset e acesso ao caminho nativo, incluindo dispositivos ZVOL. |
| LVM e LVM-Thin | Metadados do VG, pool e LV. O dispositivo é lido quando o LV já está ativo. Volumes inativos ficam sujeitos à ativação pelo Proxmox na partida. |
| iSCSI | Ativação dos volumes via plugin e verificação do dispositivo ou da imagem acessada por URL nativa. |
| ZFS sobre iSCSI | Consulta de metadados e verificação da imagem identificada pelo plugin. |
| Ceph RBD | Consulta dos metadados e disponibilidade da imagem com os parâmetros do plugin do Proxmox. |

O inventário inclui discos, ISO, EFI, TPM, estado de hibernação, volumes vinculados, mounts de LXC e snippets referenciados pela configuração. O Proxmox pode gerar a mídia Cloud-Init durante a partida. Caminhos absolutos explícitos são verificados, mas sua intenção de montagem deve estar representada no cadastro de um storage, como um Diretório com `is_mountpoint`. Referências embutidas em `args` do QEMU, configurações LXC de baixo nível e cadeias externas desconhecidas pelo Proxmox não são inferidas.

## API, painel e reversão

O Proxmox VE 9 registra suas rotas Perl e carrega as classes do painel web estaticamente. A integração adiciona um bloco identificado ao registro de API e uma linha identificada ao template de desktop. O restante do código da extensão fica em arquivos próprios. O painel usa os componentes e os temas ExtJS/Proxmox carregados pela sessão do usuário. As rotas passam pela autenticação, autorização e proteção CSRF existentes do Proxmox. [Registro de API do Proxmox](https://github.com/proxmox/pve-manager/blob/master/PVE/API2.pm) · [Template de desktop do Proxmox](https://github.com/proxmox/pve-manager/blob/master/www/index.html.tpl)

O instalador confere a versão e os arquivos do `pve-manager` antes de editar. Guarda cópias locais, substitui os arquivos atomicamente e aplica a reversão removendo apenas os blocos marcados. Triggers do dpkg verificam e reaplicam as integrações após alterações nos arquivos originais. Arquivos desconhecidos são tratados como incompatíveis para preservar o controle do administrador sobre o host. O histórico do node é local. A configuração compartilhada fica no `pmxcfs` e usa seu lock para serializar alterações.

| Operação | Rota sob `/api2/json` | Permissão |
| --- | --- | --- |
| Ler e alterar configuração do Datacenter | `GET`, `PUT /cluster/storage-dependencies` | `Sys.Audit` ou `Sys.Modify` em `/` para leitura, `Sys.Modify` para alteração |
| Ler e alterar overrides | `GET`, `PUT /nodes/{node}/storage-dependencies/config` | Mesmas permissões no caminho `/nodes/{node}`. Alterar ou redefinir o mapa de dependências entre guests também exige `Sys.Modify` em `/`. |
| Ler fila, sondas e histórico | `GET /nodes/{node}/storage-dependencies/status` | `Sys.Audit` no node. Visibilidade por recurso conforme `VM.Audit` e `Datastore.Audit`. Diagnósticos de recursos exigem `Sys.Syslog` e visibilidade das dependências. Diagnósticos globais brutos são reservados a `root@pam`. |

As escritas exigem o `digest` devolvido pela leitura. A interface é integrada ao cliente de desktop do Proxmox, com suporte aos seus temas claro e escuro.

## Validação em um host Proxmox VE 9 de laboratório

1. Instale o pacote e verifique a interface com contas de auditoria e administração. Confirme que as permissões de leitura e gravação das configurações correspondem ao esperado.
2. Configure VMs ou LXCs de teste com `onboot` ligado e desligado. Use um guest somente local, um somente remoto e outro com ambos. Aplique ordens e atrasos diferentes. Reinicie o node com o storage remoto indisponível e confirme a partida do guest local e a fila dos dependentes.
3. Restaure o acesso remoto por menos que `stableSeconds`, interrompa novamente e confirme que a janela reinicia. Restaure de forma contínua e confirme que os volumes ausentes mantêm apenas os seus dependentes na fila. Confirme ordem e atraso observando as tasks.
4. Em cluster, teste perda e recuperação de quorum, um recurso HA, migração durante a fila e um disparo manual concorrente. Reinicie o agendador durante uma task em progresso e verifique o histórico e a recuperação da fila.
5. Em um NFS de teste com I/O bloqueado, confira se os cgroups das sondas não crescem por tentativa. Restabeleça o NFS e observe a recuperação sem intervenção sobre os processos dos guests.
6. Atualize `pve-manager` e confirme que os ganchos foram reaplicados. Remova a extensão, confira a retirada do drop-in e das rotas customizadas, e reinicie para confirmar o autostart nativo.

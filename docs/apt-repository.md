# Repositório APT do Storage Check

O repositório distribui `proxmox-storage-dependencies` para Debian 13 (Trixie) com Proxmox VE 9. O pacote tem arquitetura `all` e é indexado para `amd64` e `arm64` na suíte `trixie`, componente `main`. Uma instalação anterior pode receber a atualização pelo mesmo identificador Debian.

## Configurar o Cloudflare R2

1. Crie um bucket dedicado ao APT no R2. Em **Settings → Custom Domains**, vincule `packages.infcraft.net`. A zona `infcraft.net` precisa estar na mesma conta Cloudflare que o bucket.
2. Crie um token da API do R2 com permissão **Object Read & Write**, limitado a esse bucket. Guarde **Access Key ID** e **Secret Access Key** para o GitHub Actions. Use o endpoint S3 da conta, no formato `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`, para a publicação.
3. Configure o cache para respeitar os cabeçalhos de origem. Se a zona usa regras de cache, aplique **Bypass cache** a `/dists/trixie/InRelease` e `/install.sh`. Os objetos em `pool/` e `by-hash/` podem ter cache longo. Preserve esses objetos nas regras de ciclo de vida para que clientes com um índice anterior terminem seus downloads. [Domínio personalizado do R2](https://developers.cloudflare.com/r2/buckets/public-buckets/) · [Operações condicionais do R2](https://developers.cloudflare.com/r2/api/s3/conditional-operations/)

## Criar a chave e configurar o GitHub

Crie uma chave de assinatura dedicada ao arquivo APT e guarde uma cópia privada em local seguro. Use o fingerprint completo da chave primária.

```bash
gpg --quick-generate-key 'Storage Check APT Archive' ed25519 sign 2y
gpg --list-secret-keys --with-fingerprint 'Storage Check APT Archive'
```

Em **Settings → Secrets and variables → Actions** no repositório do GitHub, configure os valores abaixo. A publicação usa essas credenciais somente no job de release.

| Tipo | Nome | Valor |
| --- | --- | --- |
| Secret | `R2_ACCESS_KEY_ID` | Access Key ID do token R2 |
| Secret | `R2_SECRET_ACCESS_KEY` | Secret Access Key do token R2 |
| Secret | `GPG_PRIVATE_KEY` | Chave privada exportada com `gpg --armor --export-secret-keys "$fingerprint"` |
| Secret | `GPG_PASSPHRASE` | Senha da chave, quando definida |
| Variable | `R2_BUCKET` | Nome do bucket, por exemplo `storage-check` |
| Variable | `R2_ENDPOINT` | Endpoint S3 da conta, por exemplo `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`, sem caminho |
| Variable | `GPG_FINGERPRINT` | Fingerprint completo da chave primária |

Defina a variável de shell `fingerprint` com o fingerprint completo mostrado pelo GnuPG. Com `gh` autenticado e o repositório selecionado, a chave pode ser enviada ao Secret sem criar um arquivo no projeto.

```bash
gpg --armor --export-secret-keys "${fingerprint:?Defina o fingerprint da chave APT}" | gh secret set GPG_PRIVATE_KEY
```

Restrinja a criação e alteração das tags de versão a quem pode publicar o pacote. As tags apontam para o código executado pela publicação e para o `.deb` que será distribuído. A publicação normal preserva o objeto da chave pública. Planeje a renovação desse objeto e dos keyrings dos nodes antes da expiração. A troca da chave primária requer uma transição explícita de confiança, pois o publicador valida o índice anterior e o instalador confere a chave já instalada. [Secrets do GitHub Actions](https://docs.github.com/en/actions/security-for-github-actions/security-guides/using-secrets-in-github-actions) · [Regras para tags do GitHub](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets)

## Publicar uma versão

Use uma tag `v<versão>` igual ao campo `Version` em `debian/control`. Para distribuir uma versão nova, como `0.2.2`, atualize esse campo, crie a tag no commit correspondente e envie ao GitHub.

```bash
git tag -a v0.2.2 -m 'Storage Check 0.2.2'
git push origin v0.2.2
```

Também é possível disparar o workflow publicando uma release associada à tag. Se o repositório usa releases imutáveis, envie a tag para que o workflow possa anexar o `.deb` e `SHA256SUMS` antes de publicar a release. O workflow executa os testes, compila o pacote e compara a versão do artefato com a tag. Use uma nova versão Debian para distribuir alterações. [Publicação de releases no GitHub](https://docs.github.com/en/repositories/releasing-projects-on-github/managing-releases-in-a-repository)

Use uma versão e uma tag novas ao alterar o conteúdo de um pacote já distribuído. A opção **Re-run jobs** do GitHub usa o mesmo commit da execução original. [Reexecução de workflows do GitHub](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs)

### Republicar no R2 usando uma release existente

Use este fluxo para recuperar uma publicação APT ou corrigir o destino R2 de um pacote já distribuído. Com o workflow atualizado na branch padrão do repositório, abra **Actions → Publish Storage Check → Run workflow**, selecione a branch padrão e informe a tag publicada, por exemplo `v0.2.1`, no campo `release_tag`.

O job baixa o `.deb` e o `SHA256SUMS` anexados à release e confere o hash e a versão antes de assinar e publicar no R2. A release no GitHub permanece disponível com o pacote que já foi distribuído. [Execução manual de workflows](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)

### Corrigir objetos enviados com o nome do bucket como prefixo

Na variável `R2_ENDPOINT`, use o endereço S3 da conta até `.r2.cloudflarestorage.com`. Em `R2_BUCKET`, use apenas o nome do bucket. A AWS CLI já inclui o bucket na requisição. Depois de corrigir as variáveis, republique a release existente pelo workflow manual e confira `install.sh`, `storage-check-archive-keyring.asc` e `dists/trixie/InRelease` na raiz do bucket. Preserve os objetos já publicados durante a validação. Se o domínio continuar retornando um 404 em cache para um objeto presente na raiz, invalide a URL específica. [Endpoint S3 do R2](https://developers.cloudflare.com/r2/get-started/s3/) · [Invalidação por URL](https://developers.cloudflare.com/cache/how-to/purge-cache/purge-by-single-file/)

### Consistência durante a publicação

1. O `reprepro` prepara uma distribuição temporária com a versão corrente. O publicador verifica a assinatura do `InRelease` existente, quando presente, para comparar a versão publicada e seu checksum. Uma versão mais antiga ou um pacote diferente com a mesma versão é recusado.
2. O publicador escreve os pacotes em `pool/` e os índices com nomes baseados em hash. Objetos existentes são conferidos antes de serem reutilizados. O repositório anuncia `Acquire-By-Hash` e o instalador usa `By-Hash: force` para que o APT busque o índice indicado por aquele `InRelease`.
3. Depois que todos os objetos de que o índice depende estiverem disponíveis, o publicador grava `dists/trixie/InRelease` com uma escrita condicional no R2. Um cliente que leu o índice anterior continua usando seus hashes e seu pacote. A escrita condicional também detecta a alteração da referência por outra publicação.

`InRelease` contém a assinatura e o conteúdo do índice de nível superior em um único objeto. A raiz do bucket também disponibiliza `/install.sh` e `/storage-check-archive-keyring.asc`. A chave privada e a base de dados temporária do `reprepro` ficam no runner. [Configuração By-Hash do APT](https://manpages.debian.org/trixie/apt/sources.list.5.en.html) · [Manual do reprepro](https://manpages.debian.org/trixie/reprepro/reprepro.1.en.html)

## Validar e usar no node

Após a primeira publicação bem-sucedida, execute como root em um node de teste.

```bash
apt install curl
curl -fsSL https://packages.infcraft.net/install.sh | bash
apt-cache policy proxmox-storage-dependencies
apt install proxmox-storage-dependencies
```

Na primeira instalação, o bootstrap obtém o script e a chave por HTTPS. Para conferir a identidade da chave usando um fingerprint obtido por um canal independente, passe `--fingerprint` ao instalador.

```bash
curl -fsSL https://packages.infcraft.net/install.sh | bash -s -- --fingerprint "$fingerprint"
```

O instalador valida Debian 13 e Proxmox VE 9, grava a chave dedicada em `/etc/apt/keyrings/storage-check-archive-keyring.gpg` e configura `/etc/apt/sources.list.d/storage-check.sources` com `Signed-By`. A nova execução reutiliza a mesma identidade de assinatura. O arquivo da origem pode ser inspecionado com `cat` e sua versão candidata com `apt-cache policy`. [Verificação de assinaturas do APT](https://manpages.debian.org/trixie/apt/apt-secure.8.en.html)

As versões seguintes aparecem na interface **Node → Updates** após a atualização dos índices. Pelo terminal, use `apt update` e `apt install --only-upgrade proxmox-storage-dependencies` para atualizar somente este pacote.

### Gerar um arquivo assinado localmente

Com `reprepro`, GnuPG, Python e `dpkg` disponíveis, gere um repositório de teste sem acesso ao R2. Use um `GNUPGHOME` de teste que contenha a chave correspondente ao fingerprint.

```bash
make deb
GPG_FINGERPRINT="$fingerprint" bash apt/publish.sh \
  --stage-only /tmp/storage-check-apt dist/proxmox-storage-dependencies.deb
```

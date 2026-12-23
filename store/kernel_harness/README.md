# Kernel Harness pack

A chat assistant for a company's own files. It answers work questions with any model provider, hosted or local. The
figures in an answer are checked by code against the cell, page or formula they came from and link to it, and a figure
that fails is removed. A few kinds of number are not checked, such as one the question itself gave; the product's
README lists them.

## It starts empty

The image holds no files, formulas, kernels, people or keys. The first start makes an empty company on the mounted
volume. Its admin then signs in on the page, uploads files and adds people; formulas and kernels are proposed in the
chat or loaded on the admin page, `/admin`. Later starts serve the same company.

## Run it

```
python -c "import hashlib,secrets;t=secrets.token_urlsafe(24);print('token:',t,'\nhash: ',hashlib.sha256(t.encode()).hexdigest())"
docker build -t kernel-harness block_store/packs/kernel_harness
docker run -p 8080:8080 --read-only --cap-drop ALL --tmpfs /tmp:mode=1777 -v kernel-harness:/var/lib/kharness \
  -e COMPANY_NAME="..." -e KHARNESS_ADMIN_TOKEN_SHA256=<the hash> -e ANTHROPIC_API_KEY=... kernel-harness
```

Open http://localhost:8080 and sign in with the token.

## Environment variables

Nothing is baked in, and the pack holds no credentials.

| Variable | Default | Purpose |
| --- | --- | --- |
| `COMPANY_NAME` | none | the company's name; needed for the first start only |
| `KHARNESS_ADMIN_TOKEN_SHA256` | none | the sha256 of the first admin's token; needed at every start |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `DEEPSEEK_API_KEY` | none | one is enough; a provider without its key is skipped |
| `LOCAL_MODEL`, `LOCAL_MODEL_URL` | none | a model on the company's own machines, for every data class, and its OpenAI-compatible address as the container reaches it; set both or neither. Read at the first start only: later, change `company/harness.json` on the volume |
| `KHARNESS_HOME` | `/var/lib/kharness` | the mounted volume: config, data and everything the server writes. A folder mounted in its place must belong to user 10001 |
| `PORT` | `8080` | the port it serves |

`/api/health` says the server is up. `/api/ready` says a model can be called; without any key or local model it is 503.

## Network posture

At run time the server calls only the model providers whose keys are set, and the local model's address. It loads
nothing else from the internet, and neither does its page. The build uses the network for the base image, Debian's
security updates and the hash-pinned Python packages.

## Release gate

The image build runs `scripts/release_gate.py`: it starts an empty company, signs in, checks that nothing is shipped in
it, and starts it a second time. A failure stops the build.

## Store catalog

`manifest.json` follows `store_pack.v1`. The folder goes to `block_store/packs/kernel_harness` as it is; the listing
at `GET /v1/store/packs` picks it up from there. It is made by `scripts/build_store_pack.py` in the harness's own
repository, which fills in the version, the wheel and the lock file; change it there, not in the Store.

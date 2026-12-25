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

## Checked calculators

A company's own Python functions can run as formulas (the product's README, "Checked calculators"). The image ships
none. To add them, with the container stopped or running:

```
docker cp surface.py <container>:/var/lib/kharness/company/data/calculators/surface.py   # create the folder first
docker exec <container> kharness lock-calculators --config /var/lib/kharness/company/harness.json
docker restart <container>
```

Then load the formulas that name them on `/admin`. The server runs only files that were locked by that command, and a
file changed or added since stops the next start with its name. Each call runs in a child process with no environment,
an empty folder under `/tmp`, 512 MB of memory and 5 seconds (`limits.calc_memory_mb` and
`limits.calc_time_limit_seconds` in `company/harness.json`).

An input of a calculator formula may be a choice (`"choices": [...]`) or a list (`"list_of": [...]`) as well as a
number; a kernel may hold steps and no example when it names no formula (the product's README, "Loading formulas and
kernels").

A calculator may import the standard library and the packages this image installs (`requirements.lock`). For another
package, build your own image on this one and install it there, pinned by hash:

```
FROM kernel-harness
USER root
COPY extra.lock /tmp/extra.lock
RUN python -m ensurepip && python -m pip install --no-cache-dir --require-hashes -r /tmp/extra.lock \
    && python -m pip uninstall --yes pip && rm /tmp/extra.lock
USER 10001:10001
```

## Network posture

At run time the server calls only the model providers whose keys are set, and the local model's address. It loads
nothing else from the internet, and neither does its page. The build uses the network for the base image, Debian's
security updates and the hash-pinned Python packages.

## Release gate

The image build runs `scripts/release_gate.py`: it starts an empty company, signs in, checks that nothing is shipped in
it, and starts it a second time. Then it puts a calculator of its own in that company: a file that is not locked must
stop the start, an upload naming a file that is not locked must be refused, and two formulas of one locked function
must run in the child process and be published. A calculator that takes a choice and a list must be published and
shown that way, and refused on a choice outside its list; a kernel of practice must be published and shown as one,
and refused when it names a formula. A failure stops the build.

## Store catalog

`manifest.json` follows `store_pack.v1`. The folder goes to `block_store/packs/kernel_harness` as it is; the listing
at `GET /v1/store/packs` picks it up from there. It is made by `scripts/build_store_pack.py` in the harness's own
repository, which fills in the version, the wheel and the lock file; change it there, not in the Store.

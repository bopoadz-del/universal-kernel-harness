"""The BOQ example is anonymised: no tracked file names the project, its parties, places, references or dates.

The identifying words were read from the source document's cover sheet, summary headers, bill title rows and line
descriptions. This test must not repeat them, so it holds only salted sha256 hashes of each lowercased word or phrase
(words joined by one space) and compares them with the hashes of every 1- to 3-word sequence in the tracked files.
"""

import hashlib
import re
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
SALT = "kharness-boq-anonymity-v1:"
MAX_WORDS = 3
FORBIDDEN = frozenset(
    {
        "2cb3ffa28e98a3d1cd5a7a47ab5e6d52755f32c9b89a1ba76cb84b37fa6380ca",
        "8d810774e5f982e33fb12a4c669a33a855562a3cf7465725503f4cebca082f35",
        "600ca6948d013ea9a22d5b019716855adddf3ddeecb2ecb1be1474303c8b20c3",
        "3a428fbc64d1685948a6f05cb7aefc50d244279d70177123e46da6540dc1dc8a",
        "e9e44b83d3a3fdd6879746a541294458963e11c3eae32a83286ea30319ab9fe0",
        "a543591c43f1c14f26aa149f80d3a2649c50cce5fdd87ddc1e438e6548e3b473",
        "7abd3122b33b3538111a66427234d2000b5c79a3676c2aa98dc22a5d637c9305",
        "7b82be54f650567566d0892496c4ad0e820f2c5d344d9daebe398e0e75789d52",
        "3139a977533361f985df4985c6a34e3283822cc83d7d68256085fd92f0f5edfc",
        "7388733060b6cc8f05abc41a2c91840bc5a6a182311450942143b8f3c1f89922",
        "517fd6ff9a2d1b95d7436f9c23a4d3b87978460f64c1d7eb0d9ab2e15f16274f",
        "f9278f24f9cacf7447c82ce8fd87fa0fecd91edf9ea0b228730effb1c4492f5b",
        "5ccc48cc540a0b72f4e0eeb562bfba8aba809a68fb27dced836f1230975efb4a",
        "b6eb7d0109d87089536db827343c819f24203b23d8bcbe63d7501824e4a5aa70",
        "e8a0cb3bf366ed6ca496acba7ec0e10104b7af17802a9ff2c854590a570e4d20",
        "088d96c7b4b758d097c605a64e81fd80d1cd27211e9c7cea6a3c9b030212f4bc",
        "b75a117f2c81bd0e9a6340d67f1e4445ad0d44ad39a414b2cc6cbf443ec11c14",
        "ee2a40c5fa6b64ab539a8a7e802a8b2ff14efad416b458081ea3023f5f5ea396",
        "67938bb9a137b572d0a277c1d0d9a3532fb48e5f5fcb8c93e0599777380709ba",
        "229deeff14539ffdb576c9b83728e53508033255f33fea7929ac4967b0d666ca",
        "c842af6e85adbbdca0d6d9eb974d2c16705a48d6e55490b6ab0c6b36a65febf6",
        "99f88e5cf704f0e2a7c64c05c38777c808ca5cfe1cc53b2bf52767f56dd72cfb",
        "28f743b23a95c7514ed41cde4497e24c0d57b9683477cd98d53430cacdce7672",
        "8335cdf47974688c3657b2ef7cb72ee8d303c8ab1ee65f9c77f55cf877e96416",
        "c81fe3a248c77a22913385248d4d58dd765bb2f802465c86f1dd9611b1e7fa8b",
        "aebc1a7ed3b26214bbd703e066ea274c4a7cd09167104268415532fe6f78786f",
        "c6bdd88a39ade1eea50df8f5785b032b96e7b4bf5248b614dd01a913ae73a781",
        "1d0d82e77b95cb3de19c41c5a8e2cad315bb6cc036910c94e15dce425bcc78a1",
        "33760c95310b21f5ed954d52d98849879d847066b824a95127cdc97a82ddda52",
        "69eb61a7a5256d2ed3f26b6d3b62b9f8779fefa8bae2d37f1e091a85e79ce456",
        "6ac9aa53a82b5c992c52b0e6e2f2fb13afa31f98167f607a87d64c51758d3ce5",
        "b2c86fce67aa0a0a28958292033e4cd115cd5f19fae0e0ba9f5418088da10d2d",
        "6a82f5dc92a2b4d3c918ae5b258fef03f234a7cedb3c8be93c2e101818085c4e",
        "ee67424c3dfa5135b76b0bec6f7681f799e6283df52190c28d5bb45d5739f834",
        "742df70e826c867f0741d8803136854370af7354402348d0c29fb3ca08f3a44b",
        "32d37e7c164963e890b6b29baa252c51cd08877ce69fde5e953753370c642aa4",
        "d509631306c39e496c92bb4d7a1c1a0caea9005599d400b4852372f9ef419bb9",
        "941eb676015e3c4541771c3fd2445bc3df247d72c96a7fc11bed9f1fbe49059a",
        "73de867d268f8106eb2e535c94b93c7264696c988651275824c59160f5cdebd4",
        "5d7d8ab2e82537572cf5369566eb7eeb42ab96df89bc0c2ad5bf1583d6d63988",
        "b272fd277382569534377e7a14e0f4bfa51c8b6de26b227f33b2921dbb49d278",
        "6178438f8be9a81bf96dcf05edfd3085b3b9962565caa9c959bbe9af3dfdcc50",
        "fa031498f37e3f8f4195c5b911cc2948f7799a09167a82ded970ffa22c2339e3",
        "3823a6c5d80b6c8bec80d352f574ffe37e5effe381404481a095df061ba243d9",
        "e81df021cac94a70051ed7424ba8bd36ed493e11905613a5c7409979fe81f5a0",
        "75abe1f285cd0adb4748474b0a9595328aa3387c545f7965ab2a71e3bb946aad",
        "de99b6ffe7441403f059326c8eb2b5f9deb87a18cf724205d9686dfcb1318d68",
        "ee61ae7fe2ef4e8a46e1ca7c41957de818373a10e155dd95cef8972b816a332f",
        "0be5d8e73d3ab9e4ecafd00338fe7acf0d22598c557c42f6829aa01a4972afdf",
        "f7132faada04d487f051a6bc1a3653cc7f7698d4bf172c4ee5343f38b2d3d4d7",
        "a4e69cea0359d76da2b37ead68e1412e643c9017164ef422be5b2381576239b2",
        "98611b8df905366815cfe0a08865de85a8c8d2b39fee16b76295729f74cd7bff",
        "9135c32d5b010f88555e1c8c321207136beb5811ec4b73a12ad43116320d357b",
        "a644de26bbfdf670f852ac4597f7e050aa16f9e8e245e4ca0c2c278d42ef859e",
        "656b3f10843fe5a5a9b99509aa15bccceb6700f8e8c146e755e9d788a294e312",
    }
)
SCANNED = ("example", "scripts", "tests", "kharness", "deploy", ".github", "README.md", "Dockerfile", "pyproject.toml")
SKIP_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}


def digest(phrase: str) -> str:
    return hashlib.sha256((SALT + phrase).encode()).hexdigest()


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def hits(text: str) -> set[str]:
    """Where a forbidden word or phrase occurs: sequences are read within one line (one cell of a workbook)."""
    found = set()
    for line_no, line in enumerate(text.splitlines(), start=1):
        w = words(line)
        for n in range(1, MAX_WORDS + 1):
            for i in range(len(w) - n + 1):
                if digest(" ".join(w[i : i + n])) in FORBIDDEN:
                    found.add(f"line {line_no}, word {i + 1} ({n}-word sequence)")
    return found


def text_of(path: Path) -> str:
    if path.suffix in (".xlsx", ".xlsm"):
        wb = openpyxl.load_workbook(path, read_only=True)
        parts = [ws.title for ws in wb.worksheets]
        props = wb.properties
        parts += [str(getattr(props, k) or "") for k in ("creator", "title", "subject", "description", "keywords")]
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                parts += [str(v).replace("\n", " ") for v in row if v is not None]  # one cell, one line
        wb.close()
        return "\n".join(parts)
    return path.read_text(encoding="utf-8", errors="replace")


def tracked_files() -> list[Path]:
    out = []
    for name in SCANNED:
        p = ROOT / name
        if p.is_file():
            out.append(p)
        elif p.is_dir():
            out += [f for f in sorted(p.rglob("*")) if f.is_file() and not SKIP_PARTS & set(f.parts)]
    return out


def test_the_forbidden_list_is_hashed_and_matches_whole_words():
    assert len(FORBIDDEN) >= 50 and all(re.fullmatch(r"[0-9a-f]{64}", h) for h in FORBIDDEN)
    assert not hits("bill of quantities, AED, concrete work, provisional sums")


def test_no_tracked_example_or_source_file_carries_an_identifying_word():
    files = tracked_files()
    assert any(f.name == "boq.xlsx" for f in files)  # the derived workbook itself is scanned, cell by cell
    found = {}
    for f in files:
        if f.suffix in (".pyc", ".png", ".jpg", ".gz", ".tar"):
            continue
        h = hits(f.name + "\n" + text_of(f))
        if h:
            found[str(f.relative_to(ROOT))] = sorted(h)[:5]
    assert not found, f"identifying words of the source document found in: {found}"

import importlib.util
import os
from pathlib import Path
import re
import tempfile
import unittest

def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False


HAS_SENTENCEPIECE = _has_module("sentencepiece")
HAS_MOSHI_OFFLINE = all(
    _has_module(mod)
    for mod in ("moshi.offline", "numpy", "sentencepiece", "sphn", "torch")
)


def _parse_version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


def _find_cached_personaplex_tokenizer() -> Path | None:
    override = os.environ.get("PERSONAPLEX_TOKENIZER_PATH")
    if override:
        candidate = Path(override)
        return candidate if candidate.is_file() else None

    hub_roots: list[Path] = []
    if os.environ.get("HF_HUB_CACHE"):
        hub_roots.append(Path(os.environ["HF_HUB_CACHE"]))
    if os.environ.get("HF_HOME"):
        hub_roots.append(Path(os.environ["HF_HOME"]) / "hub")
    hub_roots.append(Path.home() / ".cache" / "huggingface" / "hub")

    for hub_root in hub_roots:
        snapshots_dir = hub_root / "models--nvidia--personaplex-7b-v1" / "snapshots"
        if not snapshots_dir.is_dir():
            continue
        for candidate in sorted(snapshots_dir.glob("*/tokenizer_spm_32k_3.model")):
            if candidate.is_file():
                return candidate
    return None


@unittest.skipUnless(HAS_SENTENCEPIECE, "requires sentencepiece")
class TestSentencePieceTokenizer(unittest.TestCase):
    def test_installed_version_is_patched(self) -> None:
        import sentencepiece

        parsed = _parse_version_tuple(sentencepiece.__version__)
        self.assertGreaterEqual(parsed, (0, 2, 1))
        self.assertLess(parsed, (0, 3, 0))

    def test_temporary_model_round_trip_and_id_to_piece(self) -> None:
        import sentencepiece

        corpus_lines = [
            "<system> You are a helpful conversational assistant. <system>",
            "<system> You enjoy having a good conversation about technology. <system>",
            "Hello there, how can I help you today?",
            "SentencePiece tokenizer smoke test for PersonaPlex.",
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            corpus_path = Path(tmp_dir) / "corpus.txt"
            model_prefix = Path(tmp_dir) / "tiny_spm"
            corpus_path.write_text("\n".join(corpus_lines) + "\n", encoding="utf-8")

            sentencepiece.SentencePieceTrainer.train(
                input=str(corpus_path),
                model_prefix=str(model_prefix),
                vocab_size=48,
                model_type="unigram",
                character_coverage=1.0,
                minloglevel=2,
            )
            model_path = f"{model_prefix}.model"
            tokenizer = sentencepiece.SentencePieceProcessor(model_path)

            self.assertEqual(tokenizer.get_piece_size(), 48)
            prompt = "<system> You are a helpful conversational assistant. <system>"
            token_ids = tokenizer.encode(prompt)
            self.assertIsInstance(token_ids, list)
            self.assertGreater(len(token_ids), 0)
            self.assertTrue(
                all(isinstance(tid, int) and 0 <= tid < 48 for tid in token_ids)
            )
            self.assertEqual(tokenizer.decode(token_ids), prompt)

            pieces = [tokenizer.id_to_piece(tid) for tid in token_ids]
            self.assertTrue(all(isinstance(p, str) and len(p) > 0 for p in pieces))
            reconstructed = "".join(p.replace("\u2581", " ") for p in pieces).strip()
            self.assertEqual(reconstructed, prompt)

    def test_cached_personaplex_tokenizer_model(self) -> None:
        model_path = _find_cached_personaplex_tokenizer()
        if model_path is None:
            self.skipTest("cached PersonaPlex tokenizer_spm_32k_3.model not present")

        import sentencepiece

        tokenizer = sentencepiece.SentencePieceProcessor(str(model_path))
        self.assertEqual(tokenizer.get_piece_size(), 32000)

        base_prompt = (
            "You enjoy having a good conversation. "
            "Have a deep conversation about technology. Your name is Jane."
        )
        if HAS_MOSHI_OFFLINE:
            from moshi.offline import wrap_with_system_tags

            wrapped = wrap_with_system_tags(base_prompt)
            self.assertEqual(wrap_with_system_tags(wrapped), wrapped)
        else:
            wrapped = f"<system> {base_prompt} <system>"

        token_ids = tokenizer.encode(wrapped)
        self.assertIsInstance(token_ids, list)
        self.assertGreater(len(token_ids), 5)
        self.assertTrue(
            all(isinstance(tid, int) and 0 <= tid < 32000 for tid in token_ids)
        )
        self.assertEqual(tokenizer.decode(token_ids), wrapped)

        pieces = [tokenizer.id_to_piece(tid) for tid in token_ids]
        self.assertTrue(all(isinstance(p, str) and len(p) > 0 for p in pieces))
        reconstructed = "".join(p.replace("\u2581", " ") for p in pieces).strip()
        self.assertEqual(reconstructed, wrapped)


if __name__ == "__main__":
    unittest.main()

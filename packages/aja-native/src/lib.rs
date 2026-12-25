use base64::Engine;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use sha2::{Digest, Sha256};
use std::sync::OnceLock;
use tiktoken_rs::CoreBPE;

/// SHA256 of the vendored cl100k_base blob (vendor/cl100k_base.tiktoken.sha256).
const VENDOR_BLOB_SHA256: &str =
    "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7";

const CL100K_PATTERN: &str = "(?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\\r\\n\\p{L}\\p{N}]?\\p{L}+|\\p{N}{1,3}| ?[^\\s\\p{L}\\p{N}]+[\\r\\n]*|\\s*[\\r\\n]+|\\s+(?!\\S)|\\s+";

/// Verify checksum and parse a tiktoken BPE blob into a `CoreBPE`.
fn build_bpe(blob: &str, expected_sha256: &str) -> Result<CoreBPE, String> {
    let digest = Sha256::digest(blob.as_bytes());
    let hex: String = digest.iter().map(|b| format!("{:02x}", b)).collect();
    if hex != expected_sha256 {
        return Err(format!(
            "Vendored tokenizer checksum mismatch: expected {}, got {}",
            expected_sha256, hex
        ));
    }

    let mut encoder = rustc_hash::FxHashMap::default();
    for (i, line) in blob.lines().enumerate() {
        let mut parts = line.split(' ');
        let Some(raw) = parts.next() else {
            return Err(format!("Tokenizer blob line {}: missing token", i));
        };
        let Ok(token) = base64::engine::general_purpose::STANDARD.decode(raw) else {
            return Err(format!("Tokenizer blob line {}: base64 decode failed", i));
        };
        let Some(rank_raw) = parts.next() else {
            return Err(format!("Tokenizer blob line {}: missing rank", i));
        };
        let Ok(rank) = rank_raw.parse::<u32>() else {
            return Err(format!("Tokenizer blob line {}: invalid rank", i));
        };
        encoder.insert(token, rank);
    }

    // Special tokens are intentionally empty: all callers count ordinary text
    // via `encode_ordinary`, so untrusted strings like `<|endoftext|>` cannot
    // collapse to a single special-token ID.
    let special_tokens = rustc_hash::FxHashMap::default();
    CoreBPE::new(encoder, special_tokens, CL100K_PATTERN)
        .map_err(|e| format!("CoreBPE creation failed: {}", e))
}

/// Lazily-initialized offline tokenizer. Stores Result inside the OnceLock so
/// a corrupted vendored blob surfaces as an error instead of panicking.
fn get_bpe() -> Result<&'static CoreBPE, String> {
    static BPE: OnceLock<Result<CoreBPE, String>> = OnceLock::new();
    let init = BPE.get_or_init(|| {
        let cl100k_base = include_str!("../vendor/cl100k_base.tiktoken");
        build_bpe(cl100k_base, VENDOR_BLOB_SHA256)
    });
    match init {
        Ok(bpe) => Ok(bpe),
        Err(e) => Err(e.clone()),
    }
}

fn bpe_or_err() -> PyResult<&'static CoreBPE> {
    get_bpe().map_err(|e| PyValueError::new_err(format!("Failed to load tokenizer: {}", e)))
}

#[inline]
fn count_ordinary_tokens(bpe: &CoreBPE, text: &str) -> usize {
    bpe.encode_ordinary(text).len()
}

/// Offline cl100k_base token counter treating all text (including special-token
/// markers such as `<|endoftext|>`) as ordinary text.
#[pyfunction]
fn count_tokens(py: Python<'_>, text: &str) -> PyResult<usize> {
    let bpe = bpe_or_err()?;
    // GIL-free: tokenization is pure CPU work on Send+Sync static state.
    py.detach(|| Ok(count_ordinary_tokens(bpe, text)))
}

/// Batch cl100k_base token counter borrowing Python string buffers via
/// `PyBackedStr` (no upfront `String` cloning) and releasing the GIL.
#[pyfunction]
fn count_tokens_batch(py: Python<'_>, texts: Vec<PyBackedStr>) -> PyResult<Vec<usize>> {
    let bpe = bpe_or_err()?;
    py.detach(move || {
        Ok(texts
            .iter()
            .map(|text| count_ordinary_tokens(bpe, text))
            .collect())
    })
}

/// The AJA Native Python module (offline cl100k_base tokenizer only).
#[pymodule]
fn aja_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(count_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(count_tokens_batch, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sha256_hex(s: &str) -> String {
        Sha256::digest(s.as_bytes())
            .iter()
            .map(|b| format!("{:02x}", b))
            .collect()
    }

    #[test]
    fn vendored_blob_loads_with_valid_checksum() {
        assert!(get_bpe().is_ok());
    }

    #[test]
    fn empty_string_has_zero_tokens() {
        let bpe = get_bpe().expect("bpe init");
        assert_eq!(count_ordinary_tokens(bpe, ""), 0);
    }

    #[test]
    fn basic_ascii_counts_match_cl100k() {
        let bpe = get_bpe().expect("bpe init");
        assert_eq!(count_ordinary_tokens(bpe, "hello world"), 2);
        assert_eq!(
            count_ordinary_tokens(bpe, "AJA is a durable execution runtime."),
            8
        );
    }

    #[test]
    fn special_token_strings_count_as_ordinary_text() {
        let bpe = get_bpe().expect("bpe init");
        // As special tokens each of these would be 1 token; as ordinary text they
        // must tokenize into multiple tokens so untrusted input cannot spoof counts.
        for marker in [
            "<|endoftext|>",
            "<|fim_prefix|>",
            "<|fim_middle|>",
            "<|fim_suffix|>",
            "<|endofprompt|>",
        ] {
            let count = count_ordinary_tokens(bpe, marker);
            assert!(
                count > 1,
                "expected ordinary multi-token count for {marker}, got {count}"
            );
        }
    }

    #[test]
    fn unicode_emoji_and_multiline_code_tokenize_safely() {
        let bpe = get_bpe().expect("bpe init");
        let sample = "fn main() {\n    println!(\"héllo 世界 🚀\");\n}\r\n";
        assert!(count_ordinary_tokens(bpe, sample) > 5);
    }

    #[test]
    fn checksum_mismatch_returns_err() {
        let err = build_bpe("YQ== 0\n", "0".repeat(64).as_str())
            .err()
            .expect("expected checksum error");
        assert!(err.contains("checksum mismatch"), "unexpected err: {err}");
    }

    #[test]
    fn malformed_blob_lines_return_err() {
        let bad_b64 = "!!!not_base64!!! 0\n";
        assert!(build_bpe(bad_b64, &sha256_hex(bad_b64))
            .err()
            .expect("expected base64 error")
            .contains("base64"));

        let missing_rank = "YQ==\n";
        assert!(build_bpe(missing_rank, &sha256_hex(missing_rank))
            .err()
            .expect("expected missing rank error")
            .contains("missing rank"));

        let bad_rank = "YQ== nope\n";
        assert!(build_bpe(bad_rank, &sha256_hex(bad_rank))
            .err()
            .expect("expected invalid rank error")
            .contains("invalid rank"));
    }
}

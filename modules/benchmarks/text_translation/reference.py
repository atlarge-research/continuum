"""Extract ordered reference text using the packaged, pinned offline model."""
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, '/opt/continuum/text-translation/subscriber')
import translation_runtime
import torch

corpus = Path('/tmp/corpus')
assert hashlib.sha256(corpus.read_bytes()).hexdigest() == (
    '33db49d914c3a468e207e7428264217d99684ee872367393bdc63546615c1db4')
with corpus.open() as stream:
    lines = [line.strip() for line in stream.readlines()]
assert len(lines) == 53
model, tokenizer = translation_runtime.load_translation_components()
result = {
    'kind': 'ContinuumMaintainedTranslationReference', 'schema_version': 1,
    'qualification': 'Offline locked-model output consistency only',
    'corpus_sha256': hashlib.sha256(corpus.read_bytes()).hexdigest(),
    'model_revision': '8aad73b34ff36c090e7fc8a2eb7e2e7cca235d31',
    'runtime_sha256': hashlib.sha256(Path(translation_runtime.__file__).read_bytes()).hexdigest(),
    'packages': {name: importlib.metadata.version(name)
                 for name in ('torch', 'transformers', 'tokenizers', 'sentencepiece')},
    'torch_threads': torch.get_num_threads(),
    'torch_interop_threads': torch.get_num_interop_threads(),
    'thread_environment': {name: os.environ.get(name)
                           for name in ('OMP_NUM_THREADS', 'MKL_NUM_THREADS')},
    'model_files': {p.name: hashlib.file_digest(p.open('rb'), 'sha256').hexdigest()
                    for p in sorted(translation_runtime.ARTIFACT_DIR.iterdir()) if p.is_file()},
    'entries': [],
}
for text in lines:
    began = time.monotonic()
    translated = model.generate(**tokenizer([text], return_tensors='pt', padding=True))
    output = [tokenizer.decode(t, skip_special_tokens=True) for t in translated][0]
    result['entries'].append({'input': text, 'output': output,
                              'reference_elapsed_seconds': time.monotonic()-began})
    print(json.dumps({'line': len(result['entries']), 'output': output}), flush=True)
assert result['entries'][0]['output'] == (
    'Op een uitzonderlijk warme avond begin juli kwam er een jongeman uit het garret '
    'waarin hij in S verbleef.')
Path('/tmp/reference.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')

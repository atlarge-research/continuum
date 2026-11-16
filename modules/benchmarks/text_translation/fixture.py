"""Small predeclared first-pilot expectation; no model or generated binary assets."""

PINS = {
    'publisher': {
        'source_ref': 'redplanet00/continuum-text-translation-publisher@sha256:'
                      '502142b93182c63f1225165f44d0308537aac95ee75a99b6f0ba19e668f6f6bf',
        'config_digest': 'sha256:5fab1472b1ba67c56b86dcb48c7d9aeee270604a42514f0edf6f853988f57cfe',
    },
    'subscriber': {
        'source_ref': 'redplanet00/continuum-text-translation-subscriber@sha256:'
                      '9aac61a0a1f0fe8938db7283b7f09ab9f9c5f84d95467fa267e9ca3220aabd26',
        'config_digest': 'sha256:8973a8d27ba02c08b5dbbc43329a1c8f54c56a887945e3520cc10bab63167417',
    },
}

FIXTURE = {
    'schema_version': 1,
    'release': 'en-nl-8aad73b-r1',
    'model': 'Helsinki-NLP/opus-mt-en-nl',
    'model_revision': '8aad73b34ff36c090e7fc8a2eb7e2e7cca235d31',
    'corpus_sha256': '33db49d914c3a468e207e7428264217d99684ee872367393bdc63546615c1db4',
    'corpus_selection': 'First baked corpus line after str.strip(), one processing child',
    'expectation_source': 'application/text_translation/PROVENANCE.md historical smoke observation',
    'limit': 'Predeclared first-pilot candidate; no historical image binding or accuracy claim. '
             'The full selected fixture and R14 standard/Verizon cases remain unqualified.',
    'entries': [{
        'input': 'On an exceptionally hot evening early in July a young man came out of the '
                 'garret in which he lodged in S.',
        'output': 'Op een uitzonderlijk warme avond begin juli kwam er een jongeman uit het '
                  'garret waarin hij in S verbleef.',
    }],
}


def expected_count(options):
    """Preserve the published publisher's exact floating point pacing calculation."""
    count = int((float(options['frequency']) / 10) * options['duration'])
    if not 1 <= count <= len(FIXTURE['entries']):
        raise ValueError('Translation count exceeds the predeclared qualified-prefix candidate')
    return count

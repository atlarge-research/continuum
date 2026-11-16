"""Locked full-corpus text expectations; no model or generated binary assets."""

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
    'corpus_selection': 'All 53 baked corpus lines after str.strip(), one processing child',
    'expectation_source': 'Offline reference using the pinned published platform images; see '
    'reference.py and reference.Dockerfile',
    'limit': 'Locked-model output consistency only; no model accuracy or historical-equivalence '
    'claim. Full native R14 standard/Verizon qualification remains pending.',
    'reference': {
        'qualification': 'Offline locked-model output consistency only',
        'source_reference_sha256': (
            '4f6ba7aea57fd6580136b15d7db623a7'
            'c5cb1d34d6e60f5331c5880a7f3c8c35'
        ),
        'recipes_sha256': {
            'reference.py': 'ee78e316715b25f04e0bae69882050bf1b48d4dda0f12b8b77e8dbf050847000',
            'reference.Dockerfile': (
                'cdea42e6e78c4ef23831ac42d4484f12'
                '102102682f39813c28d06fe8dce57cc9'
            ),
        },
        'runtime_sha256': '480480d6ffb803b1544e6df85b8ceee29c0e4b94ee19e701b6bf896f1e27896f',
        'reference_observations': {
            'packages': {
                'torch': '2.5.1+cpu',
                'transformers': '4.46.3',
                'tokenizers': '0.20.3',
                'sentencepiece': '0.2.0',
            },
            'torch_threads': 4,
            'torch_interop_threads': 4,
            'thread_environment': {'OMP_NUM_THREADS': None, 'MKL_NUM_THREADS': None},
            'model_files': {
                'README.md': '0a0fbb867d334fca38994124f7416196e0323d7749edd307a512bb41b9b9e486',
                'config.json': 'd64feaab43c91ef67f7c743ba539f520ce554abcca859f67a00b1346e01bb48c',
                'generation_config.json': (
                    '73e1fcce590b8c914675349db051e860'
                    'ccec134280f7cea30e36cb1ac04bedad'
                ),
                'model.lock.json': (
                    '20aaadfa8fee046b6407643a1c440470'
                    '86bf0f14aeda4268c969cd918968a16f'
                ),
                'pytorch_model.bin': (
                    '8b2ff97027f9b35904984dca8508ab63'
                    '3dfffc4e58c7fbedb7eb236d2a937a36'
                ),
                'source.spm': 'd05781fde84b8793191528a7a176e1b17f96265388f602379ee6ae3139f59141',
                'target.spm': 'f538d23d4b30641cd97c608d2a83890d503aa1286a5560f19ef949404a786e94',
                'tokenizer_config.json': (
                    '3414714550ffa39dd0882835044b0363'
                    'b0ef2ff8d845d806cc139aca5dfaa3ba'
                ),
                'vocab.json': '52ef60fa185ed5a6a6e75a4ea45de99582f1c1493df1c072a784489697407b2b',
            },
        },
    },
    'entries': [
        {
            'input': 'On an exceptionally hot evening early in July a young man came out of the '
            'garret in which he lodged in S.',
            'output': 'Op een uitzonderlijk warme avond begin juli kwam er een jongeman uit het '
            'garret waarin hij in S verbleef.',
        },
        {
            'input': 'Place and walked slowly, as though in hesitation, towards K. bridge.',
            'output': 'Plaats en liep langzaam, alsof in aarzeling, richting K. brug.',
        },
        {
            'input': 'He had successfully avoided meeting his landlady on the staircase. His '
            'garret was under the roof of a high,',
            'output': 'Hij had met succes zijn hospita op de trap vermeden. Zijn garret was '
            'onder het dak van een hoge,',
        },
        {
            'input': 'five-storied house and was more like a cupboard than a room. The landlady '
            'who provided him with garret, dinners,',
            'output': 'Vijf verdiepingen huis en was meer als een kast dan een kamer. De hospita '
            'die hem voorzien van Garret, diners,',
        },
        {
            'input': 'and attendance, lived on the floor below, and every time he went out he '
            'was obliged to pass her kitchen, the',
            'output': 'en aanwezig, woonde op de verdieping beneden, en elke keer als hij ging '
            'hij was verplicht om haar keuken te passeren, de',
        },
        {
            'input': 'door of which invariably stood open. And each time he passed, the young '
            'man had a sick, frightened feeling,',
            'output': 'De deur stond altijd open... en elke keer als hij voorbijging... had de '
            'jongeman een ziek, bang gevoel.',
        },
        {
            'input': 'which made him scowl and feel ashamed. He was hopelessly in debt to his '
            'landlady, and was afraid of meeting her.',
            'output': 'Dat maakte hem beschaamd en beschaamd. Hij was hopeloos in schuld aan '
            'zijn huisvrouw, en was bang om haar te ontmoeten.',
        },
        {
            'input': 'This was not because he was cowardly and abject, quite the contrary; but '
            'for some time past he had been in an',
            'output': 'Dit was niet omdat hij laf en verachtelijk was, integendeel, maar al '
            'enige tijd geleden was hij in een',
        },
        {
            'input': 'overstrained irritable condition, verging on hypochondria. He had become '
            'so completely absorbed in himself,',
            'output': 'Overtrainde prikkelbare conditie, vergging op hypochondria. Hij was zo '
            'volledig opgenomen in zichzelf geworden,',
        },
        {
            'input': 'and isolated from his fellows that he dreaded meeting, not only his '
            'landlady, but anyone at all. He was',
            'output': 'en geïsoleerd van zijn medemensen die hij vreesde te ontmoeten, niet '
            'alleen zijn hospita, maar iedereen. Hij was',
        },
        {
            'input': 'crushed by poverty, but the anxieties of his position had of late ceased '
            'to weigh upon him. He had given',
            'output': 'verpletterd door armoede, maar de angsten van zijn positie had de laatste '
            'tijd opgehouden te wegen op hem. Hij had gegeven',
        },
        {
            'input': 'up attending to matters of practical importance; he had lost all desire to '
            'do so. Nothing that any landlady',
            'output': 'Hij had alle zin verloren om dit te doen. Niets dat een hospita',
        },
        {
            'input': 'could do had a real terror for him. But to be stopped on the stairs, to be '
            'forced to listen to her trivial,',
            'output': 'Maar om op de trap gestopt te worden, gedwongen te worden naar haar '
            'triviaal te luisteren,',
        },
        {
            'input': 'irrelevant gossip, to pestering demands for payment, threats and '
            'complaints, and to rack his brains for excuses,',
            'output': 'irrelevante roddels, om eisen te stellen aan betaling, bedreigingen en '
            'klachten, en om zijn hersenen te kraken voor excuses,',
        },
        {
            'input': 'to prevaricate, to lie—no, rather than that, he would creep down the '
            'stairs like a cat and slip out unseen.',
            'output': 'Om te voorkomen, om te liegen, in plaats van dat, hij zou kruipen van de '
            'trap als een kat en glippen ongezien.',
        },
        {
            'input': 'This evening, however, on coming out into the street, he became acutely '
            'aware of his fears.',
            'output': 'Maar vanavond, toen hij op straat kwam, werd hij zich scherp bewust van '
            'zijn angsten.',
        },
        {
            'input': '“I want to attempt a thing like that and am frightened by these trifles,” '
            'he thought, with an odd',
            'output': 'Ik wil proberen een ding als dat en ben bang voor deze kleinigheden, '
            'dacht hij, met een vreemde',
        },
        {
            'input': 'smile. “Hm... yes, all is in a man’s hands and he lets it all slip from '
            'cowardice, that’s an axiom. It would',
            'output': 'Lach... ja, alles zit in een man zijn handen en hij laat het allemaal '
            'glippen uit lafheid, dat is een axioma.',
        },
        {
            'input': 'be interesting to know what it is men are most afraid of. Taking a new '
            'step, uttering a new word is what they',
            'output': 'Interessant om te weten waar mannen het meest bang voor zijn. Een nieuwe '
            'stap zetten, een nieuw woord uitspreken is waar ze bang voor zijn.',
        },
        {
            'input': 'fear most.... But I am talking too much. It’s because I chatter that I do '
            'nothing. Or perhaps it is that I',
            'output': 'vrees de meeste... Maar ik praat te veel. Het is omdat ik klets dat ik '
            'niets doen. Of misschien is het dat ik',
        },
        {
            'input': 'chatter because I do nothing. I’ve learned to chatter this last month, '
            'lying for days together in my den',
            'output': 'chatter omdat ik niets doe. Ik heb geleerd om te kletsen deze laatste '
            'maand, liegen voor dagen samen in mijn hol',
        },
        {
            'input': 'thinking... of Jack the Giant-killer. Why am I going there now? Am I '
            'capable of that? Is that serious? It is',
            'output': 'Waarom ga ik daar nu heen?',
        },
        {
            'input': 'not serious at all. It’s simply a fantasy to amuse myself; a plaything! '
            'Yes, maybe it is a plaything.”',
            'output': 'Het is gewoon een fantasie om mezelf te amuseren; een speelbal! Ja, '
            'misschien is het een speelbal.',
        },
        {
            'input': 'The heat in the street was terrible: and the airlessness, the bustle and '
            'the plaster, scaffolding, bricks,',
            'output': 'De hitte in de straat was verschrikkelijk; en de luchtloosheid, de drukte '
            'en het gips, steigers, bakstenen,',
        },
        {
            'input': 'and dust all about him, and that special Petersburg stench, so familiar to '
            'all who are unable to get out of',
            'output': 'en stof om hem heen, en die speciale Petersburg stank, zo bekend voor '
            'iedereen die niet in staat zijn om uit te komen',
        },
        {
            'input': 'town in summer—all worked painfully upon the young man’s already '
            'overwrought nerves. The insufferable stench',
            'output': 'stad in de zomer alles werkte pijnlijk op de jongeman . . . . . . . . . . '
            '. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . '
            '. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . '
            '. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . '
            '. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . '
            '. .',
        },
        {
            'input': 'from the pot-houses, which are particularly numerous in that part of the '
            'town, and the drunken men whom he met',
            'output': 'uit de pottenbakkerijen, die bijzonder talrijk zijn in dat deel van de '
            'stad, en de dronken mannen die hij ontmoette',
        },
        {
            'input': 'continually, although it was a working day, completed the revolting misery '
            'of the picture. An expression of the',
            'output': 'De Commissie is van mening dat de Europese Raad van Essen een belangrijke '
            'stap heeft gezet in de richting van de verwezenlijking van de interne '
            'markt en dat de Europese Unie een belangrijke rol moet spelen bij de '
            'verwezenlijking van de interne markt.',
        },
        {
            'input': 'profoundest disgust gleamed for a moment in the young man’s refined face. '
            'He was, by the way, exceptionally handsome,',
            'output': 'De diepste walging gleed een moment in de jongeman verfijnd gezicht. Hij '
            'was, trouwens, uitzonderlijk knap,',
        },
        {
            'input': 'above the average in height, slim, well-built, with beautiful dark eyes '
            'and dark brown hair. Soon he sank into',
            'output': 'boven het gemiddelde in hoogte, slank, goed gebouwd, met mooie donkere '
            'ogen en donkerbruin haar. Spoedig zonk hij in',
        },
        {
            'input': 'deep thought, or more accurately speaking into a complete blankness of '
            'mind; he walked along not observing what',
            'output': 'diepe gedachte, of nauwkeuriger spreken in een volledige leegte van de '
            'geest; hij liep langs niet observeren wat',
        },
        {
            'input': 'was about him and not caring to observe it. From time to time, he would '
            'mutter something, from the habit of talking',
            'output': 'Van tijd tot tijd mompelde hij iets, van de gewoonte om te praten.',
        },
        {
            'input': 'to himself, to which he had just confessed. At these moments he would '
            'become conscious that his ideas were sometimes',
            'output': 'op zichzelf, die hij zojuist had bekend. Op deze momenten zou hij zich '
            'bewust worden dat zijn ideeën soms',
        },
        {
            'input': 'in a tangle and that he was very weak; for two days he had scarcely tasted '
            'food.',
            'output': 'In een twist, en dat hij zeer zwak was; twee dagen lang had hij '
            'nauwelijks voedsel geproefd.',
        },
        {
            'input': 'He was so badly dressed that even a man accustomed to shabbiness would '
            'have been ashamed to be seen in the street in',
            'output': 'Hij was zo slecht gekleed dat zelfs een man die gewend was aan sjofelheid '
            'zich zou schamen om gezien te worden op straat in',
        },
        {
            'input': 'such rags. In that quarter of the town, however, scarcely any shortcoming '
            'in dress would have created surprise. Owing',
            'output': 'Zulke vodden. In die wijk van de stad, echter, nauwelijks een gebrek in '
            'jurk zou hebben veroorzaakt verrassing.',
        },
        {
            'input': 'to the proximity of the Hay Market, the number of establishments of bad '
            'character, the preponderance of the trading',
            'output': 'de nabijheid van de Hooimarkt, het aantal inrichtingen met een slecht '
            'karakter, het overwicht van de handel',
        },
        {
            'input': 'and working class population crowded in these streets and alleys in the '
            'heart of Petersburg, types so various were',
            'output': 'en de bevolking van de werkende klasse druk in deze straten en steegjes '
            'in het hart van Petersburg, types zo verschillende waren',
        },
        {
            'input': 'to be seen in the streets that no figure, however queer, would have caused '
            'surprise. But there was such accumulated',
            'output': 'te zien in de straten dat geen enkele figuur, hoe vreemd ook, verrassing '
            "zou hebben veroorzaakt. Maar er was zo'n opgestapeld",
        },
        {
            'input': 'bitterness and contempt in the young man’s heart, that, in spite of all '
            'the fastidiousness of youth, he minded',
            'output': 'bitterheid en minachting in het hart van de jongeman, dat hij, ondanks '
            'alle standvastigheid van de jeugd, dacht',
        },
        {
            'input': 'his rags least of all in the street. It was a different matter when he met '
            'with acquaintances or with former',
            'output': 'Het was een andere zaak toen hij kennis maakte of met oud-leden.',
        },
        {
            'input': 'fellow students, whom, indeed, he disliked meeting at any time. And yet '
            'when a drunken man who, for some',
            'output': 'medestudenten, die hij inderdaad niet graag ontmoette op elk moment. En '
            'toch wanneer een dronken man die, voor sommigen',
        },
        {
            'input': 'unknown reason, was being taken somewhere in a huge waggon dragged by a '
            'heavy dray horse, suddenly shouted at him',
            'output': 'onbekende reden, werd meegenomen ergens in een enorme waggon gesleept '
            'door een zwaar dray paard, plotseling schreeuwde naar hem',
        },
        {
            'input': 'as he drove past: “Hey there, German hatter” bawling at the top of his '
            'voice and pointing at him—the young man',
            'output': 'toen hij voorbij reed: Hé daar, Duitse hoedenmaker schreeuwend op de top '
            'van zijn stem en wijzend op hem de jongeman',
        },
        {
            'input': 'stopped suddenly and clutched tremulously at his hat. It was a tall round '
            'hat from Zimmerman’s, but completely worn',
            'output': 'Het was een lange ronde hoed van Zimmermans, maar volledig gedragen',
        },
        {
            'input': 'out, rusty with age, all torn and bespattered, brimless and bent on one '
            'side in a most unseemly fashion. Not shame,',
            'output': 'Uit, roestig van leeftijd, allemaal gescheurd en bespat, brimless en '
            'gebogen aan één kant op een zeer ongepaste manier.',
        },
        {
            'input': 'however, but quite another feeling akin to terror had overtaken him.',
            'output': 'Maar een ander gevoel van terreur had hem ingehaald.',
        },
        {
            'input': '“I knew it,” he muttered in confusion, “I thought so! That’s the worst of '
            'all! Why, a stupid thing like this, the',
            'output': 'Ik wist het, hij mompelde in verwarring, Ik dacht het! Dat is het ergste '
            'van alles! Waarom, een stomme ding als dit, de',
        },
        {
            'input': 'most trivial detail might spoil the whole plan. Yes, my hat is too '
            'noticeable.... It looks absurd and that makes',
            'output': 'Ja, mijn hoed is te opvallend... het ziet er absurd uit en dat maakt',
        },
        {
            'input': 'it noticeable.... With my rags I ought to wear a cap, any sort of old '
            'pancake, but not this grotesque thing. Nobody',
            'output': 'Het valt op... met mijn vodden zou ik een pet moeten dragen, een soort '
            'oude pannenkoek, maar niet dit groteske ding.',
        },
        {
            'input': 'wears such a hat, it would be noticed a mile off, it would be '
            'remembered.... What matters is that people would',
            'output': "draagt zo'n hoed, het zou worden opgemerkt een mijl off, het zou worden "
            'herinnerd ... wat er toe doet is dat mensen zou',
        },
        {
            'input': 'remember it, and that would give them a clue. For this business one should '
            'be as little conspicuous as possible....',
            'output': 'Vergeet het niet, en dat zou hen een aanwijzing geven. Want deze zaak '
            'moet zo weinig mogelijk opvallend zijn...',
        },
        {
            'input': 'Trifles, trifles are what matter! Why, it’s just such trifles that always '
            'ruin everything....”',
            'output': "Trifles, trifles zijn wat er toe doet! Waarom, het is gewoon zo'n "
            'kleinigheden die altijd alles ruïneren....',
        },
    ],
}


def expected_count(options):
    """Preserve the published publisher's exact floating point pacing calculation."""
    count = int((float(options['frequency']) / 10) * options['duration'])
    if not 1 <= count <= len(FIXTURE['entries']):
        raise ValueError('Translation count exceeds the locked fixture prefix')
    return count

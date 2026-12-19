from types import SimpleNamespace
from action_tracker.localization.qa import _REVIEWED_CONTEXT_PAIRS, _reviewed_context_pair


def test_reviewed_context_pairs_lock_both_sides():
    assert len(_REVIEWED_CONTEXT_PAIRS) == 5
    for (sku, field, term, canonical), (name, es, zh) in _REVIEWED_CONTEXT_PAIRS.items():
        src = SimpleNamespace(sku=sku, name_es=name)
        assert _reviewed_context_pair(src, field, term, canonical, es, zh)
        for a, b in [(es+' 2', zh), (es, '不'+zh), (es, zh[:-1])]:
            assert not _reviewed_context_pair(src, field, term, canonical, a, b)
        src.sku = 'other'
        assert not _reviewed_context_pair(src, field, term, canonical, es, zh)

def test_sealed_category():
    from action_tracker.operations.file_localization import _verified_category_recovery
    url = 'https://www.action.com/es-es/p/3220067/megaalbum-de-pegatinas/'
    digest = 'bd00074187be00aa9d7ad69e0bf1d1ee3135a249f8ac8f0c7b7adface3739354'
    row = dict(sku='3220067', cat1_es='Hobby', product_url=url)
    card = dict(**row, _listing_categories=['Hobby'], _canonical_confirmation_pending=[],
                _listing_evidence_hash=digest, _listing_evidence_confidence='COMMITTED_HASH_BOUND')
    edit = dict(sku=row['sku'], field='cat1', source_recovery=dict(kind='COMMITTED_OFFICIAL_LISTING_CATEGORY',
                official_url=url, source_value='Hobby', listing_evidence_hash=digest))
    assert _verified_category_recovery(edit, row, card)
    for key in card:
        assert not _verified_category_recovery(edit, row, {**card, key: None})
    assert not _verified_category_recovery({**edit, 'field':'spec'}, row, card)

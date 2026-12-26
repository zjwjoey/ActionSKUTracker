def test_card_3219431():
    from action_tracker.operations.file_localization import _verified_category_recovery
    url = 'https://www.action.com/es-es/p/3219431/mascarilla-facial-doble-skin-bliss/'
    digest = '8362c9bd2f0b0acec1c11df9af16c1e1d114c4e808f6419a0491c8ca02c7fa30'
    row = dict(sku='3219431', cat1_es='Cuidado personal', product_url=url)
    card = dict(**row, _listing_categories=['Cuidado personal'], _canonical_confirmation_pending=[],
                _listing_evidence_hash=digest, _listing_evidence_confidence='COMMITTED_HASH_BOUND')
    edit = dict(sku=row['sku'], field='cat1', source_recovery=dict(kind='COMMITTED_OFFICIAL_LISTING_CATEGORY',
                official_url=url, source_value='Cuidado personal', listing_evidence_hash=digest))
    assert _verified_category_recovery(edit, row, card)
    for key in card:
        assert not _verified_category_recovery(edit, row, {**card, key: None})
    assert not _verified_category_recovery({**edit, 'field':'spec'}, row, card)
    for key in edit['source_recovery']:
        bad = {**edit, 'source_recovery': {**edit['source_recovery'], key: 'altered'}}
        assert not _verified_category_recovery(bad, row, card)
    assert not _verified_category_recovery(edit, row, {**card, '_listing_categories': [row['cat1_es'], 'other']})


def test_card_3207655():
    from action_tracker.operations.file_localization import _verified_category_recovery
    url = 'https://www.action.com/es-es/p/3207655/album-fotografico-con-fundas-insertables/'
    digest = 'dafd5139b55b720a2076f558c2254758b97d67cb064f90ac7b758de5a398c842'
    row = dict(sku='3207655', cat1_es='Oficina y papelería', product_url=url)
    card = dict(**row, _listing_categories=['Oficina y papelería'], _canonical_confirmation_pending=[],
                _listing_evidence_hash=digest, _listing_evidence_confidence='COMMITTED_HASH_BOUND')
    edit = dict(sku=row['sku'], field='cat1', source_recovery=dict(kind='COMMITTED_OFFICIAL_LISTING_CATEGORY',
                official_url=url, source_value='Oficina y papelería', listing_evidence_hash=digest))
    assert _verified_category_recovery(edit, row, card)
    for key in card:
        assert not _verified_category_recovery(edit, row, {**card, key: None})
    assert not _verified_category_recovery({**edit, 'field':'spec'}, row, card)
    for key in edit['source_recovery']:
        bad = {**edit, 'source_recovery': {**edit['source_recovery'], key: 'altered'}}
        assert not _verified_category_recovery(bad, row, card)
    assert not _verified_category_recovery(edit, row, {**card, '_listing_categories': [row['cat1_es'], 'other']})

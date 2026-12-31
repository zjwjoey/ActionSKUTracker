from action_tracker.operations.file_release import _unchanged_off_list_approval


def test_absent_approval_is_sealed_not_just_same_sku():
    old = {'123': {'fields': {'name': {'target':'A', 'approved': True}}}}
    assert _unchanged_off_list_approval('123', old, old)
    assert not _unchanged_off_list_approval('123', old, {})
    assert not _unchanged_off_list_approval('123', {}, old)
    for v in ['B', None, 1]:
        assert not _unchanged_off_list_approval('123', {'123':{'fields':{'name':{'target':v}}}}, old)

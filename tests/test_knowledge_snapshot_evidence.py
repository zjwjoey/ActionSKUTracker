"""CI_SAFE: candidate QA knowledge can be reconstructed from exact files."""
import pytest

from action_tracker.localization.knowledge import KnowledgeLoader
from action_tracker.operations.batch_staging import BatchStagingManager, attachment_filename
from action_tracker.operations.knowledge_snapshot_evidence import freeze_knowledge, thaw_knowledge, capture_knowledge_snapshot, load_knowledge_snapshot, capture_configured_runtime_knowledge
from action_tracker.localization.engine import LocalizationEngine
from action_tracker.operations.storage_foundation import StorageError


def test_snapshot_copies_exact_loader_inputs_and_detects_change(tmp_path):
    source = tmp_path / 'dictionary'
    source.mkdir()
    (source / 'brand_dictionary.csv').write_text('brand_name,review_status\nExample,HUMAN_REVIEWED\n', encoding='utf8')
    (source / 'custom.csv').write_text('source_phrase,zh_value\nrojo,红色\n', encoding='utf8')
    (source / 'not-loaded.txt').write_text('ignored', encoding='utf8')
    snapshot = capture_knowledge_snapshot(source)
    assert thaw_knowledge(snapshot['knowledge']) == KnowledgeLoader(source).load()
    assert [item['name'] for item in snapshot['files']] == ['brand_dictionary.csv', 'custom.csv']
    stage = BatchStagingManager(tmp_path / 'stage')
    batch = stage.stage(batch_id='knowledge', source_type='TEST_EVIDENCE', base_commit_id='C1',
        payload={'knowledge_sha256':snapshot['knowledge_sha256']}, qa_evidence={'state':'TEST_ONLY'},
        source_manifest={'files':snapshot['files']}, attachments=snapshot['attachments'])
    copied = {item['sha256']:batch.directory / attachment_filename(item['sha256']) for item in snapshot['files']}
    assert load_knowledge_snapshot(snapshot['files'], copied) == snapshot['knowledge']
    next(iter(copied.values())).write_bytes(b'tampered')
    with pytest.raises(StorageError, match='ATTACHMENT_CHANGED'):
        load_knowledge_snapshot(snapshot['files'], copied)


def test_snapshot_size_limit_blocks_without_removing_source(tmp_path):
    source = tmp_path / 'dictionary'
    source.mkdir()
    csv_file = source / 'data.csv'
    csv_file.write_bytes(b'x' * 100)
    with pytest.raises(StorageError, match='TOO_LARGE'):
        capture_knowledge_snapshot(source, max_bytes=10)
    assert csv_file.stat().st_size == 100


def test_snapshot_preserves_tuple_keys_and_sets():
    value = {'cat2_map':{('hogar','cajas'):'收纳'}, 'brands':{'A', 'B'}}
    assert thaw_knowledge(freeze_knowledge(value)) == value


def test_runtime_snapshot_rejects_policy_or_dictionary_drift(tmp_path):
    directory = tmp_path / 'dictionary'
    directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nrojo,红色\n', encoding='utf8')
    cfg = {'paths':{'dictionary':str(directory)}, 'localization':{}}
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    snapshot = capture_configured_runtime_knowledge(cfg, engine)
    assert snapshot['source_directory'] == str(directory.resolve())
    assert snapshot['policy_version'] == engine.policy_version
    with pytest.raises(StorageError, match='RUNTIME_POLICY_CHANGED'):
        capture_configured_runtime_knowledge({**cfg,'localization':{'policy_version':'other'}}, engine)
    (directory / 'custom.csv').write_text('source,target\nrojo,变更\n', encoding='utf8')
    with pytest.raises(StorageError, match='RUNTIME_CONTENT_CHANGED'):
        capture_configured_runtime_knowledge(cfg, engine)

"""tests/scale 收集 shim：测量用例定义在 measure.py（任务简报指定文件名）。

pytest 目录扫描按 ``test_*.py`` 模式收集，``measure.py`` 只有显式传文件
参数才会被收集；本模块显式重导出全部测量用例，使
``pytest tests/scale/ -q``（默认收集）与
``pytest tests/scale/measure.py -q``（简报指定入口）两种跑法等价。
用例级 ``@pytest.mark.skipif(CLIP_SCALE)`` 门禁随函数对象一起导入。
"""

from measure import (  # noqa: F401
    test_backup_window_behavior,
    test_concurrent_two_clients,
    test_measure_export_sizes,
    test_measure_index_capture_vector_sample_sizes,
    test_measure_list_resources_sizes,
    test_measure_outline_sizes,
    test_measure_search_hybrid_sizes,
    test_measure_search_keyword_sizes,
    test_measure_topics_sizes,
    test_measure_write_blocks_rebuild_sizes,
    test_pagination_mid_modify_consistency,
    test_scope_correctness_at_scale,
    test_worker_crash_lease_recovery,
    test_worker_dual_instance_no_duplicate,
    test_zzz_summary_dump,
)

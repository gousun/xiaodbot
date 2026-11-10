"""Run the maintained regression subset without hardware/cloud calls.

Usage: python tools/run_regression.py [--output path]
Historical test results are kept separately under reports/test_evidence.
"""
from pathlib import Path
import argparse
import importlib
import os
import sys
import tempfile
import unittest

PC = Path(__file__).resolve().parents[1]
PROJECT = PC.parents[1]
CASES = ['test_r109_cloud_endpoint','test_r108_run_mode','test_r107_automatic_memory','test_r107_memory_search','test_r93_capture_recovery','test_r92_audit','test_r91_desktop_runtime','test_r90_integration_features','test_r88_event_conversation','test_r87_iot','test_device_voice_http_transport','test_device_voice_busy_start_retry','test_device_voice_chunk_ack_diag','test_r83_shared_camera','test_r80_camera_audio','test_device_camera','test_wake_rtc_session','test_camera_wake_frame_fence','test_r79_runtime_settings','test_r78_idle_timeout','test_r77_assistant_endpoint','test_r76_hybrid_assistant','test_r75_local_extensions','test_r74_cloud_planner','test_r72_unified_interfaces', 'test_r47_reminders', 'test_r61_reminder_name', 'test_r71_music_codex', 'test_r68_observation_tool', 'test_r66_camera_handoff', 'test_r62_empty_asr_resume', 'test_r65_cloud_continuous', 'test_r57_model_action_control', 'test_r20_concurrent_action', 'test_r55_natural_action_replies', 'test_r63_volume_tools', 'test_r53_conversation_agent', 'test_action_voice_delivery', 'test_service_entry', 'test_trial_pipeline.TrialPipelineTests.test_truncated_local_action_output_preserves_cloud_reply_and_speaks_once', 'test_trial_pipeline.TrialPipelineTests.test_local_action_error_codes_are_fixed_categories', 'test_trial_pipeline.TrialPipelineTests.test_local_action_failure_preserves_completed_cloud_reply', 'test_trial_pipeline.TrialPipelineTests.test_unknown_local_action_error_is_not_reported_as_service_unavailable', 'test_trial_pipeline.TrialPipelineTests.test_compact_action_curves_interpolate_only_explicit_joint_channels', 'test_trial_pipeline.TrialPipelineTests.test_compact_action_rejects_unknown_duplicate_nonfinite_bounds_and_track_end']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=PROJECT/'reports/test_evidence/latest-regression.log')
    args = parser.parse_args()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    sys.path[:0] = [str(PC), str(PC/'tests')]
    for name in ('trial_pipeline','conversation_agent','device_link','final_api','cloud_action_control','service'):
        importlib.import_module(name)
    suite = unittest.defaultTestLoader.loadTestsFromNames(['test_r111_action_repair', 'test_r110_inference_priority', *CASES])
    previous = Path.cwd()
    with tempfile.TemporaryDirectory() as temporary:
        try:
            os.chdir(temporary)
            with output.open('w', encoding='utf-8') as stream:
                result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
        finally:
            os.chdir(previous)
    print({'tests': result.testsRun, 'failures': len(result.failures), 'errors': len(result.errors), 'log': str(output)})
    return 0 if result.wasSuccessful() else 1

if __name__ == '__main__':
    raise SystemExit(main())

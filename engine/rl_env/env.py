"""Gymnasium-style environment wrapper for SandBench code repair.

Exposes the sandbox scoring and patching loops as an environment.
"""
import logging
from typing import Tuple, Dict, Any

from scoring import registry as task_registry
from scoring import score as scorer
from analysis import patch_apply

logger = logging.getLogger(__name__)


class SandbenchRepairEnv:
    """A minimal Gymnasium-style environment for code repair rollouts.

    Wraps the existing runner, scorer, and review mechanisms to express
    the repair loop as obs -> action -> reward.
    """

    def __init__(self):
        self.task_id = None
        self.task = None
        self.code = ""
        self.score_before = 0.0
        self.current_score = 0.0
        self.test_output = ""
        self.infra_error = False
        self.error_message = None

    def reset(self, task_id: str, code: str) -> Dict[str, Any]:
        """Reset the environment to a new task and submission code.

        Returns observation dict.
        """
        self.task_id = task_id
        self.task = task_registry.get_task(task_id)
        if not self.task:
            raise ValueError(f"Unknown task: {task_id}")

        self.code = code
        res = scorer.score_submission(self.code, self.task)
        self.infra_error = bool(res.get("infra_error")) or res.get("score") is None
        self.error_message = res.get("error_message")
        self.score_before = None if self.infra_error else res["score"]
        self.current_score = self.score_before
        self.test_output = res.get("raw_output", "")

        return self._get_obs()

    def _get_obs(self) -> Dict[str, Any]:
        """Return the current observation state."""
        return {
            "task_id": self.task_id,
            "code": self.code,
            "score": self.current_score,
            "test_output": self.test_output,
            "infra_error": self.infra_error,
            "error_message": self.error_message,
        }

    def step(self, action: Dict[str, Any]) -> Tuple[Dict[str, Any], float | None, bool, Dict[str, Any]]:
        """Step the environment with an action.

        Actions:
          - {"type": "run_tests"}: Re-run tests on current code, step cost -0.01.
          - {"type": "submit_patch", "patch": "..."}: Apply patch, score, done=True.

        Returns (observation, reward, done, info).
        """
        action_type = action.get("type")
        info: Dict[str, Any] = {}

        if action_type == "run_tests":
            res = scorer.score_submission(self.code, self.task)
            self.infra_error = bool(res.get("infra_error")) or res.get("score") is None
            self.error_message = res.get("error_message")
            self.current_score = None if self.infra_error else res["score"]
            self.test_output = res.get("raw_output", "")
            if self.infra_error:
                info["infra_error"] = True
                info["error"] = self.error_message or "Scoring infrastructure error"
                return self._get_obs(), None, True, info
            reward = -0.01
            done = False
            return self._get_obs(), reward, done, info

        elif action_type == "submit_patch":
            if self.infra_error or self.score_before is None:
                info["infra_error"] = True
                info["error"] = self.error_message or "Baseline scoring failed"
                return self._get_obs(), None, True, info

            patch = action.get("patch", "")
            patched_code, method = patch_apply.apply_patch(self.code, patch)
            
            if patched_code is None:
                info["error"] = f"Patch failed to apply: {method}"
                reward = 0.0
                done = True
                return self._get_obs(), reward, done, info
            
            self.code = patched_code
            res = scorer.score_submission(self.code, self.task)
            self.infra_error = bool(res.get("infra_error")) or res.get("score") is None
            self.error_message = res.get("error_message")
            if self.infra_error:
                self.current_score = None
                self.test_output = res.get("raw_output", "")
                info["method"] = method
                info["infra_error"] = True
                info["error"] = self.error_message or "Patched scoring failed"
                return self._get_obs(), None, True, info

            score_after = res["score"]
            self.current_score = score_after
            self.test_output = res.get("raw_output", "")
            
            reward = score_after - self.score_before
            done = True
            info["method"] = method
            return self._get_obs(), reward, done, info

        else:
            return self._get_obs(), 0.0, True, {"error": f"Unknown action type: {action_type}"}

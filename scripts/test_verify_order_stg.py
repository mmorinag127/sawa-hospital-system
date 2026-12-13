import unittest
from unittest.mock import patch
import verify_order_stg as target


class StagingChecks(unittest.TestCase):
    env = dict(SAWA_ENVIRONMENT="stg", SAWA_PROJECT="sawahospitalsystem", SAWA_REGION="asia-northeast2",
               SAWA_DEPLOY_UNIT="order-web", SAWA_SERVICE="web-stg", SAWA_DEPLOYED_URL=target.WEB,
               SAWA_VERIFY_ORDER_ID="ORD123")

    @patch.object(target, "read")
    def test_both_prefixes_and_inspection(self, read):
        read.return_value = {"rows": [{"quantity": "2"}]}
        target.verify("parity", self.env, "Bearer synthetic")
        self.assertEqual(read.call_count, 6)
        self.assertEqual({c.args[1] for c in read.call_args_list}, {
            f"{prefix}/orders/ORD123/workflow-v2{suffix}"
            for prefix in ("", "/api", "/api/hospital") for suffix in ("", "/inspection")})

    @patch.object(target, "read")
    def test_quantity_difference_fails(self, read):
        read.side_effect = [{"quantity": "2"}, {"quantity": "3"}]
        with self.assertRaisesRegex(RuntimeError, "mismatch"):
            target.verify("parity", self.env, "Bearer synthetic")

    @patch.object(target, "read")
    def test_reject_wrong_target(self, read):
        with self.assertRaises(ValueError):
            target.verify("smoke", dict(self.env, SAWA_ENVIRONMENT="prod"), "Bearer synthetic")
        read.assert_not_called()

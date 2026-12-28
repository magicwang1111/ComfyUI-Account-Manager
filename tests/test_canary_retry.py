import unittest
from unittest.mock import Mock, patch

from canary_client import admitted, RequestRejected
from comfy_api import check


class RetryTest(unittest.TestCase):
    def rejection(self, code='api_disk_io_busy', retryable=True):
        response = Mock(status_code=503, headers={'Retry-After': '120'})
        response.json.return_value = dict(error=code, retryable=retryable, retry_after=60)
        with self.assertRaises(RequestRejected) as caught:
            check(response)
        return caught.exception

    @patch('canary_client.time.sleep')
    def test_explicit_rejection(self, sleep):
        submit = Mock(side_effect=[self.rejection(), 'task'])
        self.assertEqual(admitted(submit), 'task')
        sleep.assert_called_once_with(121)
        self.assertEqual(submit.call_count, 2)

    @patch('canary_client.time.sleep')
    def test_bounded(self, sleep):
        submit = Mock(side_effect=self.rejection())
        with self.assertRaises(RequestRejected):
            admitted(submit)
        self.assertEqual(submit.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    @patch('canary_client.time.sleep')
    def test_no_retry(self, sleep):
        for exc in (TimeoutError(), self.rejection(retryable=False), self.rejection('unknown')):
            submit = Mock(side_effect=exc)
            with self.assertRaises(type(exc)):
                admitted(submit)
            submit.assert_called_once_with()
        sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()

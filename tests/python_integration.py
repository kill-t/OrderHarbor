"""Exercise the running Python API against the isolated Compose project."""
import json
import os
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8080").rstrip("/")


def call(path, *, token="", key="", form=None, payload=None):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if key:
        headers["Idempotency-Key"] = key
    data = None
    if form is not None:
        data = urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    request = Request(BASE_URL + path, headers=headers, data=data)
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


class PythonAPIIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        status, reply = call("/user/login", form={"userName": "demo", "password": "demo123456"})
        if status != 200:
            raise RuntimeError(f"Demo login failed with HTTP {status}")
        cls.user_id = reply["data"]["id"]
        cls.token = reply["data"]["token"]

    def create_product(self, stock):
        status, reply = call("/product/create", token=self.token, form={
            "productName": f"Python integration {uuid.uuid4().hex}",
            "productNum": stock,
            "productImage": "https://example.test/image.png",
            "productUrl": "https://example.test/product",
        })
        self.assertEqual(status, 200, reply)
        return reply["data"]["id"]

    def order(self, product_id, qty, key):
        return call("/order/create", token=self.token, key=key, form={
            "userID": self.user_id, "productID": product_id, "quantity": qty, "orderStatus": 0,
        })

    def stock(self, product_id):
        status, reply = call(f"/product/{product_id}", token=self.token)
        self.assertEqual(status, 200, reply)
        return reply["data"]["productNum"]

    def test_parallel_orders_do_not_oversell(self):
        product = self.create_product(5)
        with ThreadPoolExecutor(max_workers=2) as executor:
            replies = list(executor.map(lambda key: self.order(product, 4, key),
                                        (uuid.uuid4().hex, uuid.uuid4().hex)))
        self.assertEqual(sorted(code for code, _ in replies), [200, 409], replies)
        self.assertEqual(self.stock(product), 1)

    def test_parallel_replay_returns_same_order_and_deducts_once(self):
        product = self.create_product(3)
        key = uuid.uuid4().hex
        with ThreadPoolExecutor(max_workers=2) as executor:
            replies = list(executor.map(lambda _: self.order(product, 3, key), range(2)))
        self.assertEqual([code for code, _ in replies], [200, 200], replies)
        self.assertEqual(replies[0][1]["data"]["orderID"], replies[1][1]["data"]["orderID"])
        self.assertEqual(self.stock(product), 0)
        self.assertEqual(self.order(product, 1, key)[0], 409)

    def chat(self, message, conversation_id=""):
        code, reply = call("/agent/chat", token=self.token,
                           payload={"message": message, "conversationId": conversation_id})
        self.assertEqual(code, 200, reply)
        return reply["data"]

    def test_status_follow_up_preserves_pending_cancel(self):
        product = self.create_product(6)
        code, order = self.order(product, 2, uuid.uuid4().hex)
        self.assertEqual(code, 200, order)
        order_id = order["data"]["orderID"]
        prepared = self.chat(f"取消订单 {order_id}")
        conversation = prepared["conversationId"]
        self.assertEqual(prepared["confirmation"]["orderId"], order_id)
        status = self.chat("刚才那单已经取消了吗？", conversation)
        self.assertEqual(status["toolCalls"][0]["name"], "get_order_status")
        self.assertEqual(status["toolCalls"][0]["result"]["status"], 0)
        self.assertNotIn("confirmation", status)

        repeated = self.chat("刚才那单已经取消了吗？", conversation)
        self.assertEqual(repeated["taskStatus"], "handoff")
        self.assertEqual(repeated["handoff"]["reason"], "repeated_tool_call")
        self.assertEqual(repeated["toolCalls"], [])
        self.assertEqual(self.stock(product), 4)

        confirmation = {"conversationId": conversation, "token": prepared["confirmation"]["token"]}
        self.assertEqual(call("/agent/confirm", token=self.token, payload=confirmation)[0], 200)
        self.assertEqual(self.stock(product), 6)

    def test_ambiguous_reference_and_abandon_do_not_change_inventory(self):
        product = self.create_product(6)
        order_ids = []
        for _ in range(2):
            code, order = self.order(product, 1, uuid.uuid4().hex)
            self.assertEqual(code, 200, order)
            order_ids.append(order["data"]["orderID"])
        first, second = order_ids
        conversation = self.chat(f"查询订单 {first}")["conversationId"]
        listed = self.chat("我的订单有哪些？", conversation)
        self.assertEqual(listed["toolCalls"][0]["name"], "list_my_orders")
        for message in ("取消刚才那个订单", f"取消订单 {first} 和 {second}"):
            with self.subTest(message=message):
                result = self.chat(message, conversation)
                self.assertEqual(result["taskStatus"], "needs_clarification")
                self.assertNotIn("confirmation", result)
        prepared = self.chat(f"取消订单 {second}", conversation)
        self.chat("算了，不取消", conversation)
        confirmation = {"conversationId": conversation, "token": prepared["confirmation"]["token"]}
        self.assertEqual(call("/agent/confirm", token=self.token, payload=confirmation)[0], 400)
        self.assertEqual(self.chat("确认取消", conversation)["taskStatus"], "needs_clarification")
        self.assertEqual(self.stock(product), 4)

    def test_confirmation_is_scoped_and_consumed_once(self):
        product = self.create_product(5)
        code, reply = self.order(product, 2, uuid.uuid4().hex)
        self.assertEqual(code, 200, reply)
        order_id = reply["data"]["orderID"]
        code, reply = call("/agent/chat", token=self.token, payload={"message": f"取消订单 {order_id}"})
        self.assertEqual(code, 200, reply)
        confirmation = reply["data"]["confirmation"]
        confirm = {"conversationId": reply["data"]["conversationId"], "token": confirmation["token"]}
        self.assertNotIn(confirmation["token"], json.dumps(reply["data"]["toolCalls"]))
        self.assertEqual(self.stock(product), 3)

        username = "test-" + uuid.uuid4().hex
        form = {"userName": username, "password": "test-password"}
        self.assertEqual(call("/user/create", form={**form, "nickName": "Integration"})[0], 200)
        code, reply = call("/user/login", form=form)
        self.assertEqual(code, 200, reply)
        wrong_user = reply["data"]["token"]
        self.assertEqual(call(f"/order/{order_id}", token=wrong_user)[0], 404)
        self.assertEqual(call("/agent/confirm", token=wrong_user, payload=confirm)[0], 400)

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(
                lambda _: call("/agent/confirm", token=self.token, payload=confirm), range(2)
            ))
        self.assertEqual(sorted(code for code, _ in responses), [200, 400], responses)
        self.assertEqual(self.stock(product), 5)
        code, reply = call(f"/order/{order_id}", token=self.token)
        self.assertEqual(code, 200, reply)
        self.assertEqual(reply["data"]["orderStatus"], 2)


if __name__ == "__main__":
    unittest.main()

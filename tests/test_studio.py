import unittest
from contextlib import closing

from fastapi.testclient import TestClient
from ranshe.app import create_app


class StudioTest(unittest.TestCase):
    def test_two_views_follow_the_same_isolated_cancellation(self):
        app = create_app(":memory:", env={})
        with closing(app.state.store.conn), TestClient(app) as client:
            run = client.post("/api/studio").json()["id"]
            other = client.post("/api/studio").json()["id"]
            api = "/api/studio/" + run
            lena = "/studio/" + run + "/client/cl-lena"
            before = client.get(api).json()
            self.assertEqual(before["slots"][1]["client"], "Денис Волков")
            self.assertIsNone(before["slots"][2]["client"])
            self.assertIn("Вы попросили", client.get(lena).text)
            for _ in range(2):
                self.assertEqual(client.post(api + "/cancel").status_code, 200)
            after = client.get(api).json()
            self.assertIsNone(after["slots"][1]["client"])
            case = client.get("/cases/" + after["case"]).json()
            self.assertEqual({d["client_id"] for d in case["dialogues"]}, {"cl-lena", "cl-artem"})
            self.assertEqual(client.get("/api/studio/" + other).json()["case"], None)
            chat = client.get(lena, follow_redirects=False).headers["location"]
            self.assertIn("Ваша запись", client.get(chat).text)
            self.assertTrue(client.post(chat + "/messages", json={"text":"Беру это время"}).json()["payment_id"])

"""Optional Locust load-test configuration for INFOJOY staging environments.

Run with:
    locust -f tests/locustfile.py --host=http://127.0.0.1:5000
"""

from locust import HttpUser, between, task


class InfojoyBrowserUser(HttpUser):
    wait_time = between(0.5, 2.0)

    @task(4)
    def home(self):
        self.client.get("/", headers={"Accept-Encoding": "gzip"})

    @task(2)
    def features(self):
        self.client.get("/features", headers={"Accept-Encoding": "gzip"})

    @task(2)
    def about(self):
        self.client.get("/about", headers={"Accept-Encoding": "gzip"})

    @task(1)
    def robots(self):
        self.client.get("/robots.txt")

    @task(1)
    def sitemap(self):
        self.client.get("/sitemap.xml")

    @task(1)
    def health(self):
        self.client.get("/health")

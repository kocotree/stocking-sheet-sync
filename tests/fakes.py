"""内存实现与正式存储共享占位、条件更新和到期查询接口。"""

import threading


class MemoryRecords:
    def __init__(self, prefix="test"):
        self.prefix = prefix
        self.strings = {}
        self.expirations = {}
        self._orders = {}
        self._due = {}
        self._lock = threading.RLock()

    def set(self, key, value):
        self.strings[key] = value

    def get(self, key):
        return self.strings.get(key)

    def delete(self, key):
        for index in (self.strings, self.expirations, self._orders, self._due):
            index.pop(key, None)

    def create(self, key, value, *, order_id=None, due_at=None):
        with self._lock:
            if key in self.strings:
                return False
            self.set(key, value)
            self._orders[key] = order_id
            self._due[key] = due_at
            return True

    def replace(self, key, expected, value, *, due_at=None):
        with self._lock:
            if self.get(key) != expected:
                return False
            self.set(key, value)
            self._due[key] = due_at
            return True

    def discard(self, key, expected):
        with self._lock:
            if self.get(key) == expected:
                self.delete(key)

    def orders(self, record_id):
        return [(k, self.get(k)) for k, v in self._orders.items() if v == record_id]

    def due(self, now, limit):
        return [(k,) for k, v in self._due.items() if v is not None and v <= now][:limit]

    def acquire(self, key, token, ttl):
        with self._lock:
            if not self.create(key, token):
                return False
            self.expirations[key] = ttl
            return True

    def renew(self, key, token, ttl):
        with self._lock:
            if self.get(key) != token:
                return False
            self.expirations[key] = ttl
            return True

    def release(self, key, token):
        self.discard(key, token)

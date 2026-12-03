class Bus:
    def __init__(self):
        self.words = {0: 4, 9: 1, 256: 4, 257: 180, 258: 300, 259: 220}
    async def read(self, address):
        return self.words[address]
    async def write(self, address, value):
        self.words[address] = value


class Store:
    def __init__(self, current=None):
        self.current = current
    async def load(self):
        return self.current
    async def save(self, checkpoint, *, expected):
        assert self.current == expected
        self.current = checkpoint

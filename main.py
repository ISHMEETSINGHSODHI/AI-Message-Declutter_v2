from dotenv import load_dotenv
load_dotenv()

from sie_sdk import SIEClient

client = SIEClient()
result = client.encode("BAAI/bge-m3", {"text": "Hello from SIE"})
print(len(result["dense"]), "dimensions")

from typing import Protocol


class Retriever(Protocol):
    def retrieve(self, question: str, top: int = 3) -> list[str]: ...


class AzureSearchRetriever:
    """Hybrid search: keyword + vector in one call. Azure AI Search embeds the
    question itself with the index's vectorizer, so this code never calls embed."""

    def __init__(self, search_client):
        self.search_client = search_client

    def retrieve(self, question, top=3):
        from azure.search.documents.models import VectorizableTextQuery

        vector_query = VectorizableTextQuery(
            text=question, k_nearest_neighbors=top, fields="text_vector"
        )
        results = self.search_client.search(
            search_text=question,
            vector_queries=[vector_query],
            select=["chunk"],
            top=top,
        )
        return [doc["chunk"] for doc in results]

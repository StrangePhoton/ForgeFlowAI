"""Isolated LakeForge snapshot consumer. No Spark, Java, or subprocess at request time."""

from forgeflow.lakehouse.catalog import DataProductCatalog
from forgeflow.lakehouse.models import DataProductDescriptor, DataProductQueryResult

__all__ = ["DataProductCatalog", "DataProductDescriptor", "DataProductQueryResult"]

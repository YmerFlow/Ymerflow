from sqlalchemy import Column, String, DateTime, JSON, Integer, ForeignKey, Index, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import relationship
from datetime import datetime
import uuid

from backend.database import Base


class Dataset(Base):
    __tablename__ = "datasets"

    id = Column(String(255), primary_key=True, default=lambda: str(uuid.uuid4()))
    mime_type = Column(String(255), nullable=False)
    # Nullable: a dataset registered through the construction endpoint (subplan 09 — a
    # manual-edit parts dataset) is USER-constructed, not a process output, so it carries
    # no process/version. Process-produced datasets still set all three. See
    # docs/plans/parallelization/09-manual-edits-as-parts.md (decision 3).
    process_id = Column(String(255), ForeignKey("processes.id", ondelete="CASCADE"), nullable=True, index=True)
    process_name = Column(String(255), nullable=True, index=True)  # Denormalized for search
    process_version_id = Column(Integer, ForeignKey("process_versions.id", ondelete="CASCADE"), nullable=True, index=True)
    dataset_name = Column(String(255), nullable=False, index=True)
    project_id = Column(String(255), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    # New: {files: {mime_type: url}, parts: {part_name: {files: {mime_type: url}}}} | Old: {part_name: {mime_type, file_url, geography_url}}
    # For a fan-out output assembled from the content-addressed fragment store (subplan 05), a
    # part's URLs point at wherever that part's bytes were FIRST written — this version's dir for a
    # freshly-computed (launched) fragment, or a PRIOR version's dir for a reused (linked/attached)
    # one. That is link-not-copy: the manifest references the original producer's URL rather than
    # duplicating bytes, so an unchanged part keeps byte-for-byte identity across versions. The
    # fragment's store entry (fragments/{hash}/info.json) is the commit marker + link indirection.
    parts = Column(JSON, default=dict, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    # Relationships
    project = relationship("Project", back_populates="datasets")
    process_version = relationship("ProcessVersion", foreign_keys=[process_version_id], back_populates="datasets")

    # Composite index for search
    __table_args__ = (
        Index('ix_dataset_search', 'project_id', 'process_name', 'dataset_name'),
    )

    def to_dict(self, include_storage_urls: bool = False):
        """Convert to API response format.

        Note: Requires self.process_version to be eagerly loaded to avoid greenlet errors.
        Use selectinload(Dataset.process_version) when querying.

        Args:
            include_storage_urls: If True, include storage URLs in parts for pods.
                                 If False (default), translate to HTTP URLs for frontend.
        """
        from backend.services.storage_service import translate_urls_in_dict

        # Just pass through the parts structure with URL translation
        parts = self.parts if include_storage_urls else translate_urls_in_dict(
            self.parts, to_storage=False
        )

        # Determine URL for backwards compatibility
        # New format: parts.files[mime_type]
        # Old format: parts[""].file_url
        url = None
        if "files" in self.parts:
            # New format
            url = parts.get("files", {}).get(self.mime_type)
        elif "" in self.parts:
            # Old format
            root_part = parts.get("")
            url = root_part.get("file_url") if root_part else None

        return {
            "id": self.id,
            "mime_type": self.mime_type,
            "process_id": self.process_id,
            "process_name": self.process_name,
            # Null for a user-constructed dataset (no process version) — subplan 09.
            "process_version": self.process_version.version if self.process_version else None,
            "dataset_name": self.dataset_name,
            "project_id": self.project_id,
            "parts": parts,
            "url": url,
            # The dataset's info.json manifest URL — the uniform input reference for
            # both rooted and rootless datasets (docs/plans/parallelization/
            # architecture/rootless-datasets.md "The url field"). Always present even
            # when `url` (the root file) is null, embeds the dataset id (so dependency
            # extraction still resolves it), and IS the manifest the coordinator reads
            # to enumerate parts at fan-out. Derived from any part file URL (they all
            # live under the same `/datasets/{id}/` dir); null only if the dataset has
            # no files at all.
            "info_url": self._derive_info_url(parts),
        }

    def _derive_info_url(self, parts):
        """The `.../datasets/{id}/info.json` URL, derived from any file URL in `parts`.

        `parts` is the URL-translated map (HTTP `/files/...` for the frontend, or
        storage URLs for pods), so the returned info.json URL carries the same scheme.
        """
        marker = f"/datasets/{self.id}/"

        def find(obj):
            if isinstance(obj, str):
                return (obj.split(marker)[0] + marker + "info.json") if marker in obj else None
            if isinstance(obj, dict):
                for value in obj.values():
                    found = find(value)
                    if found:
                        return found
            elif isinstance(obj, list):
                for value in obj:
                    found = find(value)
                    if found:
                        return found
            return None

        return find(parts)

    @classmethod
    def from_representation(cls, representation: dict, project_id: str, scheme: str) -> "Dataset":
        """Build a user-constructed Dataset row from its client representation.

        The write-side inverse of :meth:`to_dict` (subplan 09, decision 3). The body is
        the same ``{dataset_name?, mime_type, parts: {files?, parts: {...}}}`` shape the
        read side serves, so a caller can round-trip a (rootless) dataset: GET its
        representation → edit the parts map → POST it back.

        No bytes are copied and no storage is scanned — only the ``info.json`` manifest's
        in-memory shape is assembled here (the router writes it to storage). Server-owned
        fields are re-minted/ignored: a fresh ``id`` is assigned and ``process_id`` /
        ``process_name`` / ``process_version_id`` stay NULL (this is user-constructed, not
        a process output). Incoming ``/files/...`` HTTP URLs are translated back to
        storage URLs (inverse of the read path) so the stored manifest matches every other
        dataset on disk.

        `representation["parts"]` is the client parts map (HTTP URLs); `scheme` is the
        project backend's URL scheme (s3/gs/…) used for the HTTP→storage translation.
        """
        from backend.services.storage_service import translate_urls_in_dict

        mime_type = representation.get("mime_type")
        if not mime_type:
            raise ValueError("A dataset representation must carry a 'mime_type'.")
        parts = representation.get("parts")
        if not isinstance(parts, dict):
            raise ValueError("A dataset representation must carry a 'parts' object.")

        # Normalize to the new-format {files, parts} shape and translate URLs to storage.
        files = parts.get("files") or {}
        child_parts = parts.get("parts") or {}
        stored_parts = translate_urls_in_dict(
            {"files": files, "parts": child_parts}, to_storage=True, scheme=scheme)

        return cls(
            id=str(uuid.uuid4()),
            mime_type=mime_type,
            process_id=None,
            process_name=None,
            process_version_id=None,
            dataset_name=representation.get("dataset_name") or "dataset",
            project_id=project_id,
            parts=stored_parts,
        )

    @classmethod
    async def resolve_dependencies(cls, db: AsyncSession, dependencies: list) -> list:
        """Resolve dataset IDs to full dependency objects"""
        from sqlalchemy.orm import selectinload

        resolved = []

        for dep in dependencies:
            dataset_id = dep.get("source_dataset_id")
            if dataset_id:
                stmt = select(cls).options(
                    selectinload(cls.process_version)
                ).where(cls.id == dataset_id)
                result = await db.execute(stmt)
                dataset = result.scalar_one_or_none()

                # A user-constructed dataset (subplan 09) has no process_version, so it
                # cannot be a lineage node — skip it rather than dereferencing None.
                if dataset and dataset.process_version:
                    resolved.append({
                        "source_process_id": dataset.process_id,
                        "source_process_version": dataset.process_version.version,
                        "source_dataset_name": dataset.dataset_name,
                        "target_param_name": dep["target_param_name"]
                    })

        return resolved

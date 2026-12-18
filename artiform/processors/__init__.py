from artiform.processors.base import SectionProcessor
from artiform.processors.cleanup_policies import CleanupPoliciesProcessor
from artiform.processors.identity_mappings import IdentityMappingsProcessor
from artiform.processors.members import MembersProcessor
from artiform.processors.repositories import RepositoriesProcessor

# Order matters: repositories must exist before cleanup policies reference
# them; members and identity mappings are independent.
SECTION_PROCESSORS: list[type[SectionProcessor]] = [
    RepositoriesProcessor,
    MembersProcessor,
    IdentityMappingsProcessor,
    CleanupPoliciesProcessor,
]

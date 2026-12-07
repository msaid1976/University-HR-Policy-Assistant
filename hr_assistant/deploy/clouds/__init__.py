"""What differs between AWS, Azure and Google Cloud: state storage, secrets, the registry,
releases and rollback, the one-off jobs and the restore test.

Every release keeps the running version until the new one has proved itself:

* **AWS**: ECS blue/green with the deployment circuit breaker; the public address is smoke
  tested after the switch and the previous task definition is restored if that fails.
* **Azure** and **Google Cloud**: the new revision starts with no traffic, is smoke tested on
  its own address, receives all traffic, is tested again, and traffic goes back on failure.
"""

from hr_assistant.deploy.clouds.aws import Aws
from hr_assistant.deploy.clouds.azure import Azure
from hr_assistant.deploy.clouds.base import Cloud
from hr_assistant.deploy.clouds.gcp import Gcp

CLOUDS: dict[str, type[Cloud]] = {cloud.key: cloud for cloud in (Aws, Azure, Gcp)}

__all__ = ["CLOUDS", "Aws", "Azure", "Cloud", "Gcp"]

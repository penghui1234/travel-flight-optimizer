
# Installation Guide

Tested successfully in AWS `Tokyo` and `Singapore` regions.

For other regions, please adjust configurations as needed.

## 1. Prerequisites & System Requirements
- Target OS: Amazon Linux 2023 / `64-bit(Arm)`
- Recommended EC2 Instance Type: c7g.xlarge



## 2. Environment Setup

### 1) Install Docker

Skip this step if Docker is already installed.

```
sudo yum update -y
sudo yum install -y yum-utils
sudo yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo dnf update -y
sudo dnf install -y docker
sudo systemctl enable --now docker
sudo usermod -aG docker $USER
newgrp docker

docker --version
```

### 2) Virtual Env. Setup & Package Installation
```
sudo yum install python3.11 -y

python3.11 -m venv venv
source venv/bin/activate
pip install -r agentcore-step-cyts/requirements.txt
```

### 3) Configure AWS Credentials and default region
```
aws configure
```


## 3. Deployment Process

```
cd travel-flight-optimizer/
```

Replace `[AWS_REGION]` with your region (e.g., ap-northeast-1) and `[YOUR_KEY]`/`[YOUR_EMAIL]` with your actual key/email.

> ***Note on Asynchronous Resource Provisioning:***
>
> The `setup.py` script provisions cloud resources asynchronously.  If the script fails due to pending cloud resource creation, please wait a few minutes and re-run the command again.


```
CYTS_REGION=[AWS_REGION] \
CYTS_MODEL_PROVIDER=litellm \
CYTS_LITELLM_API_BASE=https://bedrock-mantle.ap-northeast-1.api.aws/v1 \
CYTS_LITELLM_API_KEY=[YOUR_KEY] \
CYTS_MODEL_ID=openai/openai.gpt-oss-120b \
CYTS_VALIDATOR_MODEL_PROVIDER=litellm \
CYTS_VALIDATOR_API_BASE=https://bedrock-mantle.ap-northeast-1.api.aws/v1 \
CYTS_VALIDATOR_API_KEY=[YOUR_KEY] \
CYTS_VALIDATOR_MODEL_ID=openai/zai.glm-5 \
DEFAULT_ADMIN_EMAIL=[YOUR_EMAIL] \
python deploy/setup.py
```


## 4. Test & Verification

* **Obtain the Web URL**
  Upon successful deployment, the console output will display a Web endpoint URL formatted like `https://xxx.cloudfront.net`

* **Register Admin Account**
  Open the CloudFront URL in your browser and register a new account using the `CYTS_DEFAULT_ADMIN_EMAIL`

* **Log In with Admin Privileges**
  Log in using the `CYTS_DEFAULT_ADMIN_EMAIL` credentials to automatically obtain administrator access.

* **Run Test Uploads**
  Upload the required test datasets(`rules.xlsx` and `aero.xlsx`) via the dashboard to verify system functionality.
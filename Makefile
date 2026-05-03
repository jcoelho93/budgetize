secret:
	kubectl create secret generic budgetize \
		--from-literal=anthropic-api-key= \
		--from-literal=activobank-sender=extratos@activobank.pt \
		--from-file=gmail-token.json=./gmail-token.json \
		--namespace budgetize

install:
	python3 -m pip install -r requirements.txt

build:
	docker compose build

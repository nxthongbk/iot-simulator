# syntax=docker/dockerfile:1
FROM python:3.10-slim

WORKDIR /GNET-DEV-260923-000000001-Simulator

COPY requirements.txt requirements.txt

RUN apt-get update -y

RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD [ "python","-u", "app.py"]
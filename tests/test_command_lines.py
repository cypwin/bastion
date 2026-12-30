"""Command lines that people really run, for the hiding of secrets in ``process_story``.

One list with a secret in each line, one without any. When a rule is added there, this
shows at once what it uncovers or makes unreadable elsewhere. On 2026-12-23 a round of
repairs had done both, and only a comparison like this one showed it.
"""

from __future__ import annotations

import shlex

import pytest

from bastion.process_story import hide

SECRET = "Zx9kQ2mmTr7"
NUMBER = "20241224"

# <S> stands for the secret, <N> for one that is a number, though too big for a port.
WITH_A_SECRET = r"""
psql postgresql://me:<S>@db/x
pg_dump --dbname=postgresql://me:<S>@db:5432/x -Fc
PGPASSWORD=<S> pg_dump -h db -U me x
mysql -u root -p<S> -h db x
mysql --user=root --password=<S> x
mysqladmin -uroot -p<S> status
mongosh mongodb+srv://me:<S>@c.mongodb.net/x?retryWrites=true
mongodump -u me -p <S> --db x
redis-cli -u redis://default:<S>@h:6379
redis-cli -u redis://me:<S>
x redis://me:<S>
x redis://:<S>
x redis://me:<S>/0
x --url=amqp://me:<S>?x=1
x --url redis://me:<S>#a
env REDIS_URL=redis://me:<S> x
x redis://me:<S>,redis://me:<S>
x redis://me:<S>]
x redis://me:<N>
x redis://:<N>/0
x --url=amqp://me:<N>?x=1
env REDIS_URL=redis://me:<N> x
x postgres://me:<N>/x@db/x
x postgres://me:<N>?x@db/x
helm upgrade x . --set 'a=1,db.url=mariadb://me:<N>&token=y@db/x'
redis-server --requirepass <S> --port 6379
docker run -d -e POSTGRES_PASSWORD=<S> -p 5432:5432 postgres:16
docker run --env MYSQL_ROOT_PASSWORD=<S> mysql:8
docker login -u me -p <S> ghcr.io
curl -u me:<S> https://h
curl -sSfL -H 'Authorization: Bearer <S>' https://h
curl -X POST -d token=<S> https://h
curl --data-urlencode password=<S> https://h
curl -k --user me:<S> -o out https://h
curl -xhttp://me:<S>@proxy:3128 https://h
curl --proxy http://me:<S>@proxy:3128 https://h
wget --http-password=<S> --user=me https://h
wget --header 'X-Api-Key: <S>' https://h
git clone https://me:<S>@github.com/a/b
git -c http.extraHeader='Authorization: Basic <S>' fetch
ssh-keygen -t ed25519 -N <S> -f k
sshpass -p <S> ssh me@h
sshpass -p<S> rsync -a a b
rsync -a --password-file=f rsync://me:<S>@h/x .
java -Dspring.datasource.password=<S> -jar a.jar
java -Djavax.net.ssl.keyStorePassword=<S> -jar a.jar
node server.js --jwt-secret <S> --port 80
node server.js --jwtSecret=<S>
npm publish --//registry.npmjs.org/:_authToken=<S>
python app.py --openai-api-key <S>
python app.py --hf_token=<S> --model x
python -c 'import x; x.login("<S>")'
env AWS_SECRET_ACCESS_KEY=<S> aws s3 ls
env GITHUB_TOKEN=<S> gh pr list
sudo -E env API_KEY=<S> ./run.sh
kubectl create secret generic x --from-literal=password=<S>
kubectl --token=<S> get pods
helm upgrade x . --set db.password=<S>
helm upgrade x . --set-string auth.token=<S>,replicas=2
terraform apply -var db_password=<S>
terraform apply -var=db_password=<S>
ansible-playbook -i h p.yml --extra-vars ansible_become_pass=<S>
openssl req -passout pass:<S> -x509
openssl pkcs12 -export -password pass:<S>
gpg --batch --passphrase <S> -d f.gpg
7z a -p<S> x.7z d
unzip -P <S> a.zip
zip -r -P <S> a.zip d
smbclient //h/s -U me%<S>
mount.cifs //h/s /m -o user=me,pass=<S>,uid=1000
rclone copy a b --webdav-pass <S>
restic --password-command 'echo <S>' backup
borg create ssh://me:<S>@h/repo::x .
vault login token=<S>
vault kv put secret/x value=1 password=<S>
influx --token <S> query
grafana-server cfg:security.admin_password=<S>
jupyter lab --NotebookApp.token=<S>
jupyter notebook --ServerApp.password=<S>
code-server --auth password --hashed-password <S>
ngrok http 80 --authtoken <S>
cloudflared tunnel run --token <S>
tailscale up --auth-key=<S>
wg-quick --private-key=<S>
openvpn --auth-user-pass f --askpass <S>
celery -A app worker -b redis://:<S>@h:6379/0
celery -A app flower --basic-auth=me:<S>
gunicorn app:app --env SECRET_KEY=<S>
uvicorn app:app --ssl-keyfile-password <S>
llama-server -m x.gguf --api-key <S> --port 8080
vllm serve x --api-key <S>
ollama-proxy --bearer <S>
bwrap --setenv API_KEY <S> bash
systemd-run --user -E TOKEN=<S> ./x
flatpak run --env=TOKEN=<S> app
x --config '{"password":"<S>"}'
x --client-secret <S> --client-id abc
x --clientSecret=<S>
x password=<S> user=me
x access_token:<S>
x https://h/cb?code=<S>&state=1
python3 tool.py -u me -p <S>
python -m mytool --host h -p <S>
docker exec -it box mytool -u me -p <S>
docker run --rm someimage -u me -p <S>
ssh me@h mytool -u me -p <S>
npx some-cli -u me -p <S>
cargo run -- -u me -p <S>
systemd-run --user mytool -u me -p <S>
systemd-run -p Environment=FOO=<S> x
mytool -u git:<S> https://h
mytool -u mysql:<S> https://h
mytool -u docker:<S> https://h
mytool -u git -p <S>
mytool -d /srv/git -p <S>
helm upgrade x . --set 'a=1,hook=https://h/api/x?clientId=default&code=<S>'
helm upgrade x . --set 'a=1,db.url=mysql://me:Q&<S>@db/x'
helm upgrade x . --set a=1,db.url=mysql://me:Q,<S>@db/x
helm upgrade x . --set 'a=1,db.url=mysql://me:<S>&token=y@db/x'
server -dsn 'me:Q,<S>@tcp(db:3306)/x?parseTime=true'
server 'me:<S>,x@tcp(db:3306)/x?parseTime=true'
docker run --mount type=volume,dst=/d,volume-opt=type=cifs,volume-opt=password=<S> x
etcdctl --user root:<S> get /x
helm upgrade x . --set 'replicas=2,mongo.uri=mongodb://me:<S>@db/x?authSource=admin'
helm upgrade x . --set replicas=2,db.url=postgres://me:<S>@db/auth?x=1
gcloud run deploy x --set-env-vars 'A=1,MONGO_URL=mongodb://me:<S>@db/x?token=1'
x --opt addr=h:4317,headers=Authorization:<S>
x --opt image=nginx:1.25,login=token:<S>
docker run -d hashicorp/consul:1.15 agent -encrypt <S>
x 'DefaultEndpointsProtocol=https;AccountName=x;AccountKey=<S>==;EndpointSuffix=core'
consul agent -encrypt <S>
consul agent -encrypt=<S>
consul agent --encrypt <S>
nomad agent --encrypt=<S>
x wss://h/ws?token=<S>
x --webhook https://hooks.slack.com/services/T000/B000/<S>aaaa1111bbbb2222
"""

WITHOUT = r"""
python -m pytest -n 4 tests/
python -u train.py --lr 0.001 --epochs 10
python -m http.server 8000
node /usr/bin/tsserver --max-old-space-size=4096
/usr/lib/firefox/firefox -contentproc -childID 5 -isForBrowser tab
/opt/google/chrome/chrome --type=renderer --lang=en-US --num-raster-threads=4
gnome-shell --mode=user
/usr/lib/tracker-miner-fs-3
make -j 8 all
gcc -O2 -c a.c -o a.o
ld -o a a.o -lc
cargo build --release
ffmpeg -i in.mp4 -c:v libx264 -preset slow out.mp4
rsync -avP src/ me@host:/data/
ssh -p 22 me@host
ssh -L 8080:localhost:80 me@host
tar -xzf a.tgz -C /tmp/x
find . -name '*.py' -print
grep -rn pattern src
docker run -d -p 8080:80 -v /a:/b nginx:1.27
docker compose -f a.yml up -d
docker run --user 1000:1000 nginx:1.27
apptainer run docker://ubuntu:22.04
skopeo copy docker://nginx:latest dir:/x
skopeo copy docker://library/redis:alpine oci:/x
ramalama serve ollama://smollm:135m
ramalama serve oci://models/qwen:27b
ramalama serve oci://qwen:27b
ramalama serve hf://org/model:Q4_K_M
curl http://[::1]:8080/v1
curl http://[::1]/v1
curl http://[fe80::1]:65535/v1
redis-cli -u redis://db:6379/0
docker run --mount type=volume,src=a,dst=/d nginx:1.27
kubectl get pods -n kube-system
llama-server --model /m/x.gguf --port 8080 --ctx-size 4096 -ngl 99
ollama serve
ollama run qwen3.8:27b
psql -h db -U me -d x
mysql -u root -p x
redis-server /etc/redis.conf
java -Xmx4g -jar a.jar --server.port=8080
uvicorn app.main:app --host 0.0.0.0 --port 80
npm run build
code --ms-enable-electron-run-as-node
claude --resume abc
nice -n 19 make
timeout 30 ./run.sh
systemctl --user status x
journalctl -u ollama -f
sleep 60
"""


def lines(block: str) -> list[str]:
    return [line for line in block.splitlines() if line]


@pytest.mark.parametrize("line", lines(WITH_A_SECRET))
def test_the_secret_is_hidden(line: str) -> None:
    assert "<S>" in line or "<N>" in line
    args = [part.replace("<S>", SECRET).replace("<N>", NUMBER) for part in shlex.split(line)]
    shown = " ".join(hide(args))
    assert SECRET not in shown and NUMBER not in shown, shown


@pytest.mark.parametrize("line", lines(WITHOUT))
def test_a_harmless_line_stays_readable(line: str) -> None:
    args = shlex.split(line)
    assert hide(args) == args

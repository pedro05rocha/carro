# Configuração do LIMO e validação da monitorização

## Iniciar um robô

Copia `start-limo.sh` e `camera_mode_node.py` da pasta `robot-camera/` para o robô. O script usa tmux para iniciar rosbridge, LIMO e um único gestor da DaBai DC1.

Regista primeiro o robô na consola PLATO. Consulta a porta UDP atribuída e inicia o robô com o IP real do PC que executa o Docker:

```bash
chmod +x ~/robot-camera/*.sh
cd ~/robot-camera
./start-limo.sh --robot-ip 192.168.1.106 --server-ip 192.168.1.101
```

Usa o IP do PC na mesma rede do robô (confirma-o com `ipconfig` no Windows). O backend precisa de estar publicado na LAN na porta TCP 8000; o Compose deste projeto publica-a em todas as interfaces. O robô comunica por ROSbridge na porta TCP 9090, que deve ficar acessível apenas na rede/VPN confiável. A imagem RGB e a profundidade passam pelo ROSbridge, sem depender de UDP/RTP.

Se aparecer `No route to host`, confirma a rota e o acesso a partir do robô antes de mexer no ROS:

```bash
ip route get 192.168.1.101
ping -c 3 192.168.1.101
curl -v --connect-timeout 5 http://192.168.1.101:8000/api/health
```

Substitui `192.168.1.101` pelo IP atual do PC (neste ambiente, confirmado como `192.168.1.101`). Se `curl` não conseguir chegar a `/api/health`, verifica IP, Wi-Fi/VLAN/VPN e firewall. Se a API responder mas o registo da porta falhar, confirma que o robô já foi registado na consola e que o backend está atualizado.

O gestor mantém o driver ROS 2 da Orbbec ativo com RGB e profundidade. Publica o RGB JPEG e projeta a profundidade para uma nuvem XYZ compacta no próprio LIMO, até 10 vezes por segundo. O backend só recebe essa nuvem quando **Point Cloud** está selecionado, evitando transportar a imagem de profundidade completa em cada atualização. A alternância da interface não reinicia o driver nem faz reset USB. A DaBai DC1 testada publica RGB 640×480 e profundidade 640×400. Para diagnosticar, confirma `ros2 topic hz /camera/color/image_raw`, `ros2 topic hz /camera/depth/image_raw` e `ros2 topic hz /camera/depth/points`.

## Rosbridge em Foxy

O ROS Index lista `rosbridge_suite` e `rosbridge_server` na distribuição Foxy. Foxy terminou o suporte upstream; usa pacotes compilados para essa distribuição e testa no robô antes de operação.

No LIMO:

```bash
source ~/limo_ros2_ws/install/setup.bash
export ROS_DOMAIN_ID=2
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
export ROS_LOCALHOST_ONLY=0
sudo apt update
sudo apt install ros-foxy-rosbridge-suite
ros2 launch rosbridge_server rosbridge_websocket_launch.xml address:=0.0.0.0 port:=9090
```

Se o binário apt não existir no repositório Foxy configurado, compila o branch Foxy do repositório oficial e confirma os argumentos da launch file com `--show-args`. A porta 9090 deve ser acessível apenas pelo backend ou por VPN; não a encaminhes para a Internet.

Antes de conectar o dashboard, verifica no LIMO:

```bash
ros2 topic list -t
ros2 topic info /scan
ros2 topic info /imu
ros2 topic info /odom
ros2 topic info /limo_status
ros2 topic info /cmd_vel
ros2 interface show limo_msgs/msg/LimoStatus
```

Confirma que os tipos correspondem a `sensor_msgs/msg/LaserScan`, `sensor_msgs/msg/Imu`, `nav_msgs/msg/Odometry`, `limo_msgs/msg/LimoStatus` e `geometry_msgs/msg/Twist`.

## Iniciar Grafana e Prometheus

Na raiz do projeto, configura o `.env` com credenciais próprias e inicia o stack:

```bash
cp .env.example .env
# Edita .env: define palavras-passe fortes e um LIMO_SECRET_KEY aleatório
docker compose up -d --build
```

O Grafana fica em `http://localhost:3000`. Entra com `GRAFANA_ADMIN_USER` e `GRAFANA_ADMIN_PASSWORD` de `.env` e abre **PLATO · Consola LIMO**. A consola de operação está dentro do Grafana; “Mais detalhes” abre o dashboard de gráficos históricos **LIMO Fleet - Mais detalhes**.

### Opcional: enviar métricas para Grafana Cloud

Na stack Cloud, abre **Prometheus → Details** e copia o endpoint de remote write e o ID da instância. Cria um token de Access Policy com `metrics:write`. Depois, a partir da raiz do projeto:

```bash
cp backend/prometheus/prometheus-cloud.yml.example backend/prometheus/prometheus-cloud.yml
```

Edita o ficheiro copiado com o endpoint e ID, e guarda apenas o token (sem aspas) em `backend/prometheus/grafana-cloud-token`. Não partilhes o token nem o coloques no Git. Os ficheiros locais estão ignorados pelo Git. Ativa o envio para a Cloud com:

```bash
docker compose -f docker-compose.yml -f docker-compose.cloud.yml up -d --build
```

O Prometheus continua a guardar o histórico local e encaminha as amostras para a Cloud. O painel de controlo personalizado permanece no Grafana local; na Cloud podes consultar as métricas, mas este plugin não assinado não está disponível lá. Guia oficial: https://grafana.com/docs/grafana-cloud/send-data/metrics/metrics-prometheus/prometheus-config-examples/integration-guide/.

## Validar métricas

1. Confirma que os três serviços estão ativos: `docker compose ps`.
2. Confirma a resposta do backend: `curl http://localhost:8000/api/health`.
3. Confirma o endpoint Prometheus: `curl http://localhost:8000/metrics`. Deve conter séries `limo_robot_connected` e `limo_sensor_online`; sem robôs, ainda não existem métricas com labels de robô.
4. Adiciona o LIMO na aplicação e espera a ligação.
5. Confirma os tópicos recebidos no dashboard e abre o dashboard Grafana. Os dados podem demorar até alguns segundos a aparecer.
6. A métrica de sensor fica online apenas enquanto o tópico está a publicar (janela de frescura de 5 segundos). Para validar valores, compara com `ros2 topic echo` no robô.
7. Se Prometheus não recolher, consulta `http://localhost:3000` → **Connections → Data sources → Prometheus** e valida **Prometheus → Status → Targets** (o alvo configurado é `backend:8000`).

O vetor de ranges do LiDAR é resumido à distância mínima finita e positiva. Não é apropriado publicar cada feixe como série Prometheus; mantém a visualização bruta no painel ROS quando for implementada. O painel principal e o painel personalizado do Grafana mostram a mesma transmissão de câmara autenticada. O backend recebe imagens RGB JPEG e serve MJPEG; a vista 3D é calculada a partir das imagens de profundidade e dos parâmetros intrínsecos da Orbbec.

## Teste seguro de movimento

Faz o ensaio numa área segura, com as rodas suspensas inicialmente e E-stop físico acessível. Confirma o zero em `/cmd_vel` ao largar o botão, ao perder a lease e ao desligar o bridge. A paragem web depende do backend, da rede e do bridge; valida também um watchdog/deadman independente no controlador do robô antes de teste no chão.

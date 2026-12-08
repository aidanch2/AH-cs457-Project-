import argparse
import socket
import sys
import threading
import json
import random

GracePeriod = 60

game_lock = threading.Lock()
board = ["-"] * 9
players = {}
current_turn = None
game_active = False
scores = {}
guessing_data = {}
target_number = 0


def CheckPort(port_str):
    try:
        port = int(port_str)
    except ValueError:
        raise argparse.ArgumentTypeError("Port must be an integer.")
    if not (1024 <= port <= 65535):
        raise argparse.ArgumentTypeError(f"Port must be between 1024 and 65535. Got: {port}")
    return port


def send(sock, msg_dict):
    if sock is None:
        return
    try:
        payload = json.dumps(msg_dict) + "\n"
        sock.sendall(payload.encode("utf-8"))
    except (ConnectionResetError, BrokenPipeError, OSError) as e:
        print(f"[SERVER] Send failed: {e}")


def broadcast(msg_dict):
    for pinfo in list(players.values()):
        if pinfo["status"] == "CONNECTED" and pinfo["sock"]:
            send(pinfo["sock"], msg_dict)


def checkWinConditions():
    win_cond = [
        (0, 1, 2), (3, 4, 5), (6, 7, 8),
        (0, 3, 6), (1, 4, 7), (2, 5, 8),
        (0, 4, 8), (2, 4, 6),
    ]
    for a, b, c in win_cond:
        if board[a] != "-" and board[a] == board[b] == board[c]:
            return board[a]
    if "-" not in board:
        return "Draw"
    return None


def gameReset():
    global board, current_turn, game_active, guessing_data
    for pinfo in players.values():
        if pinfo["timer"]:
            pinfo["timer"].cancel()
            pinfo["timer"] = None
    board = ["-"] * 9
    current_turn = None
    game_active = False
    guessing_data = {}


def get_opponent_id(player_id):
    for pid in players:
        if pid != player_id:
            return pid
    return None


def handle_grace_timeout(player_id):
    with game_lock:
        pinfo = players.get(player_id)
        if pinfo and pinfo["status"] == "TEMPORARILY_DISCONNECTED":
            print(f"[SERVER] Grace period expired for {player_id}. Forfeiting match.")
            opp_id = get_opponent_id(player_id)
            if opp_id:
                scores[opp_id] = scores.get(opp_id, 0) + 1
            broadcast({
                "msg_type": "GAME_OVER",
                "outcome": "FORFEIT",
                "winner": opp_id or "Remaining Player",
                "scores": scores,
            })
            del players[player_id]
            gameReset()


def clientHandler(client_sock, client_addr):
    global current_turn, target_number, game_active

    buffer = ""
    my_player_id = None
    voluntary_disconnect = False

    try:
        while True:
            while "\n" not in buffer:
                data = client_sock.recv(1024)
                if not data:
                    break
                buffer += data.decode("utf-8")

            if "\n" not in buffer:
                break

            line, buffer = buffer.split("\n", 1)
            msg = json.loads(line)
            msg_type = msg.get("msg_type")

            with game_lock:
                if msg_type == "CONNECT":
                    player_id = msg.get("player_id", "Unknown")
                    my_player_id = player_id
                    scores.setdefault(player_id, 0)

                    # Circumstance 1: reconnecting the player
                    if player_id in players and players[player_id]["status"] == "TEMPORARILY_DISCONNECTED":
                        pinfo = players[player_id]
                        if pinfo["timer"]:
                            pinfo["timer"].cancel()
                            pinfo["timer"] = None
                        pinfo["sock"] = client_sock
                        pinfo["status"] = "CONNECTED"
                        opp_id = get_opponent_id(player_id)

                        print(f"[SERVER] Player {player_id} reconnected from {client_addr}. Restoring state...")

                        # Send STATE_RESUME to returning player
                        send(client_sock, {
                            "msg_type": "STATE_RESUME",
                            "assigned_role": pinfo["role"],
                            "opponent_id": opp_id,
                            "board": board,
                            "active_turn": current_turn,
                            "scores": scores,
                            "message": f"Welcome back, {player_id}! Session restored.",
                        })

                        # Notify opponent and sync both screens
                        if opp_id and players[opp_id]["status"] == "CONNECTED":
                            send(players[opp_id]["sock"], {
                                "msg_type": "INFO",
                                "message": f"{player_id} has reconnected! Resuming match.",
                            })
                            send(players[opp_id]["sock"], {
                                "msg_type": "STATE_UPDATE",
                                "board": board,
                                "active_turn": current_turn,
                                "scores": scores,
                            })
                        continue

                    # Ciurcumstance 2: fresh connection
                    players[player_id] = {
                        "sock": client_sock,
                        "role": None,
                        "status": "CONNECTED",
                        "timer": None,
                    }
                    print(f"[SERVER] Player {player_id} connected from {client_addr}")

                    if len(players) == 1:
                        send(client_sock, {"msg_type": "LOBBY_WAIT", "message": "Waiting for Player 2..."})
                    elif len(players) == 2:
                        target_number = random.randint(1, 10)
                        broadcast({"msg_type": "PROMPT_GUESS", "message": "Guess a number 1-10 to see who goes first!"})

                elif msg_type == "GUESS":
                    player_id = msg.get("player_id")
                    guess = int(msg.get("guess", 0))
                    guessing_data[player_id] = guess

                    if len(guessing_data) == 2:
                        pids = list(guessing_data.keys())
                        p1, p2 = pids[0], pids[1]
                        dist1 = abs(target_number - guessing_data[p1])
                        dist2 = abs(target_number - guessing_data[p2])

                        if dist1 < dist2:
                            winner, loser = p1, p2
                        elif dist2 < dist1:
                            winner, loser = p2, p1
                        else:
                            guessing_data.clear()
                            old_target = target_number
                            target_number = random.randint(1, 10)
                            broadcast({
                                "msg_type": "ERROR",
                                "error_code": "TIE",
                                "message": f"Both guessed equally! Number was {old_target}. Re-rolling...",
                            })
                            broadcast({"msg_type": "PROMPT_GUESS", "message": "Guess a new number 1-10!"})
                            continue

                        players[winner]["role"] = "X"
                        players[loser]["role"] = "O"
                        current_turn = winner
                        game_active = True

                        send(players[winner]["sock"], {"msg_type": "GAME_START", "assigned_role": "X", "opponent_id": loser})
                        send(players[loser]["sock"], {"msg_type": "GAME_START", "assigned_role": "O", "opponent_id": winner})
                        broadcast({
                            "msg_type": "STATE_UPDATE",
                            "board": board,
                            "active_turn": current_turn,
                            "scores": scores,
                        })

                elif msg_type == "MOVE":
                    player_id = msg.get("player_id")
                    opp_id = get_opponent_id(player_id)

                    if opp_id and players[opp_id]["status"] == "TEMPORARILY_DISCONNECTED":
                        send(client_sock, {
                            "msg_type": "ERROR",
                            "error_code": "OPPONENT_DISCONNECTED",
                            "message": f"{opp_id} is temporarily disconnected. Waiting for them to rejoin...",
                        })
                        continue

                    if player_id != current_turn:
                        send(client_sock, {
                            "msg_type": "ERROR",
                            "error_code": "NOT_YOUR_TURN",
                            "message": "Please wait for your turn.",
                        })
                        continue

                    payload = msg.get("payload", {})
                    row = payload.get("row")
                    col = payload.get("col")
                    index = (row * 3) + col

                    if 0 <= index <= 8 and board[index] == "-":
                        board[index] = players[player_id]["role"]
                        outcome = checkWinConditions()
                        if outcome:
                            winner_name = player_id if outcome != "Draw" else "Nobody"
                            if outcome != "Draw":
                                scores[player_id] = scores.get(player_id, 0) + 1
                            broadcast({
                                "msg_type": "STATE_UPDATE",
                                "board": board,
                                "active_turn": None,
                                "scores": scores,
                            })
                            broadcast({
                                "msg_type": "GAME_OVER",
                                "outcome": outcome,
                                "winner": winner_name,
                                "scores": scores,
                            })
                            gameReset()
                        else:
                            current_turn = opp_id
                            broadcast({
                                "msg_type": "STATE_UPDATE",
                                "board": board,
                                "active_turn": current_turn,
                                "scores": scores,
                            })
                    else:
                        send(client_sock, {
                            "msg_type": "ERROR",
                            "error_code": "INVALID_MOVE",
                            "message": "That cell is already occupied or out of bounds.",
                        })
                        send(client_sock, {
                            "msg_type": "STATE_UPDATE",
                            "board": board,
                            "active_turn": current_turn,
                            "scores": scores,
                        })

                elif msg_type == "DISCONNECT":
                    voluntary_disconnect = True
                    break

    except (ConnectionResetError, BrokenPipeError) as e:
        print(f"[SERVER] Abrupt disconnect from {my_player_id or client_addr}: {e}")
    except Exception as e:
        print(f"[SERVER] Error handling client {my_player_id or client_addr}: {e}")
    finally:
        with game_lock:
            if my_player_id and my_player_id in players:
                # Only act if this thread still owns the player's current socket
                if players[my_player_id]["sock"] is client_sock:
                    opp_id = get_opponent_id(my_player_id)
                    if game_active and not voluntary_disconnect:
                        # Preserve state for grace period
                        players[my_player_id]["status"] = "TEMPORARILY_DISCONNECTED"
                        players[my_player_id]["sock"] = None
                        timer = threading.Timer(GracePeriod, handle_grace_timeout, args=(my_player_id,))
                        timer.daemon = True
                        timer.start()
                        players[my_player_id]["timer"] = timer
                        print(f"[SERVER] {my_player_id} marked TEMPORARILY_DISCONNECTED. Preserving board/scores/turn for {GracePeriod}s.")
                        if opp_id and players[opp_id]["status"] == "CONNECTED":
                            send(players[opp_id]["sock"], {
                                "msg_type": "INFO",
                                "message": f"{my_player_id} disconnected abruptly. Holding game state for {GracePeriod}s...",
                            })
                    else:
                        print(f"[SERVER] Player {my_player_id} disconnected voluntarily.")
                        del players[my_player_id]
                        if game_active:
                            if opp_id:
                                scores[opp_id] = scores.get(opp_id, 0) + 1
                            broadcast({
                                "msg_type": "GAME_OVER",
                                "outcome": "FORFEIT",
                                "winner": opp_id or "Remaining Player",
                                "scores": scores,
                            })
                            gameReset()
        client_sock.close()


def main():
    parser = argparse.ArgumentParser(description="Tic-Tac-Toe Game Server")
    parser.add_argument("-p", "--port", required=True, type=CheckPort, help="Listening port (1024-65535)")
    args = parser.parse_args()

    host = "0.0.0.0"
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_socket.bind((host, args.port))
    server_socket.listen(5)

    print(f"Server initialized on {host}:{args.port}. Waiting for connections...")

    try:
        while True:
            client_conn, client_addr = server_socket.accept()
            client_thread = threading.Thread(target=clientHandler, args=(client_conn, client_addr))
            client_thread.daemon = True
            client_thread.start()
    except KeyboardInterrupt:
        print("\nShutting down server!")
    finally:
        server_socket.close()


if __name__ == "__main__":
    main()

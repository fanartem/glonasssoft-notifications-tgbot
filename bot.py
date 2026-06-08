import asyncio
import logging
import httpx
import json
import html
from os import getenv
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.keyboard import InlineKeyboardBuilder
from datetime import datetime, timezone, timedelta

load_dotenv()
BOT_TOKEN = getenv("BOT_TOKEN")
ADMIN_CHAT_ID = getenv("ADMIN_CHAT_ID")
GL_URL = "https://regions.glonasssoft.ru/api/v3"

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

class AuthStates(StatesGroup):
    wait_login = State()
    wait_password = State()
    authenticated = State()     # Состояние, когда пользователь вошел
    wait_vehicle_add = State()  # Ожидание номера для добавления
    wait_vehicle_del = State()  # Ожидание номера для удаления
    confirm_add = State()       # Ожидание подтверждения рисков

# --- API ФУНКЦИИ ---

async def get_headers(state: FSMContext):
    data = await state.get_data()
    return {"X-Auth": data.get("token"), "Content-Type": "application/json"}

async def find_vehicle(headers, name):
    async with httpx.AsyncClient() as client:
        payload = {"name": name}
        try:
            r = await client.post(f"{GL_URL}/vehicles/find", json=payload, headers=headers)
            
            # Проверяем, что сервер вообще ответил успешно (код 200)
            if r.status_code != 200:
                print(f"Ошибка сервера: {r.status_code}, Текст: {r.text}")
                return None, None
            
            # Проверяем, не пустой ли ответ
            if not r.text.strip():
                print("Сервер прислал пустой ответ")
                return None, None

            res = r.json()
            return (res[0].get("vehicleId"), res[0].get("name")) if res else (None, None)
            
        except Exception as e:
            print(f"Общая ошибка при поиске машины: {e}")
            return None, None

async def find_notification_with_car(headers, vehicle_id):
    """Ищет уведомление (тип 0), где есть эта машина"""
    async with httpx.AsyncClient(timeout=60.0) as client:
        try:
            # 1. Получаем список всех уведомлений
            r = await client.post(f"{GL_URL}/notifications/find", json={}, headers=headers)
            all_notifs = r.json()
        
            found_notifs = []
            for n in all_notifs:
                # 2. Запрашиваем детали конкретного уведомления
                details_r = await client.get(f"{GL_URL}/notifications/{n['id']}", headers=headers)
                details = details_r.json()
                if vehicle_id in details.get("vehicleIds", []):
                    found_notifs.append(details)
            return found_notifs
        
        except httpx.ReadTimeout:
            logging.error("Сервер ГЛОНАСС слишком долго отвечал (ReadTimeout)")
            return "timeout"
        except Exception as e:
            logging.error(f"Ошибка при поиске уведомлений: {e}")
            return None

async def find_notifs_for_add(headers, vehicle_id):
    async with httpx.AsyncClient(timeout=60.0) as client:
        try:
            r = await client.post(f"{GL_URL}/notifications/find", json={}, headers=headers)
            all_notifs = r.json()
        
            available_notifs = []
            for n in all_notifs:
                details_r = await client.get(f"{GL_URL}/notifications/{n['id']}", headers=headers)
                if details_r.status_code == 200:
                    details = details_r.json()
                    
                    # Проверяем, что машины НЕТ в списке
                    v_list = details.get("vehicleIds") or details.get("objids") or []
                    if vehicle_id not in v_list:
                        available_notifs.append(details)
            return available_notifs
        
        except httpx.ReadTimeout:
            logging.error("Сервер ГЛОНАСС слишком долго отвечал (ReadTimeout)")
            return "timeout"
        except Exception as e:
            logging.error(f"Ошибка при поиске уведомлений: {e}")
            return None

async def get_user_info(headers, user_guid):
    """Получает детальную информацию (Логин, ФИО, Телефон)"""
    if not user_guid:
        return {"login": "Неизвестный ID", "name": "", "phone": ""}
    
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            r = await client.get(f"{GL_URL}/users/{user_guid}", headers=headers)
            if r.status_code == 200:
                data = r.json()
                
                login = data.get('login', 'Не указан')
                name = f"{data.get('firstName', '')} {data.get('lastName', '')}".strip()
                phone = data.get('phone', '').strip()
                
                return {"login": login, "name": name, "phone": phone}
        except Exception as e:
            logging.error(f"Ошибка при получении данных пользователя: {e}")
            
    return {"login": f"ID: {user_guid[:8]}...", "name": "", "phone": ""}

def format_telegram_user(tg_user: types.User | None) -> str:
    """Формирует строку с Telegram-пользователем, который нажал кнопку"""
    if not tg_user:
        return "Неизвестно"

    full_name = html.escape(tg_user.full_name or "Без имени")

    if tg_user.username:
        username = f"@{html.escape(tg_user.username)}"
    else:
        username = f'<a href="tg://user?id={tg_user.id}">{full_name}</a>'

    return f"{username} | ID: <code>{tg_user.id}</code>"


async def send_audit_log(
    action: str,
    v_name: str,
    notif_name: str,
    user_guid: str,
    headers: dict,
    tg_user: types.User | None = None
):
    """Формирует и отправляет лог в админскую группу"""
    if not ADMIN_CHAT_ID:
        logging.warning("ADMIN_CHAT_ID не задан в .env, лог не отправлен.")
        return

    user_data = await get_user_info(headers, user_guid)

    tz_almaty = timezone(timedelta(hours=5))
    time_now = datetime.now(tz_almaty).strftime("%d.%m.%Y %H:%M:%S")

    tg_actor = format_telegram_user(tg_user)

    user_block = (
        f"👤 <b>ГЛОНАСС аккаунт:</b>\n"
        f"   <b>Логин:</b> {html.escape(user_data['login'])}\n"
    )
    if user_data['name']:
        user_block += f"   <b>ФИО:</b> {html.escape(user_data['name'])}\n"
    if user_data['phone']:
        user_block += f"   <b>Телефон:</b> {html.escape(user_data['phone'])}\n"

    user_block += f"📱 <b>Telegram:</b> {tg_actor}\n"

    # итоговый текст сообщения
    text = (
        f"📝 <b>АУДИТ | Действие с уведомлением</b>\n\n"
        f"{user_block}"
        f"🚘 <b>Объект:</b> {html.escape(str(v_name))}\n"
        f"⚡️ <b>Действие:</b> {html.escape(str(action))}\n"
        f"🔔 <b>Уведомление:</b> {html.escape(str(notif_name))}\n"
        f"🕒 <b>Время:</b> {time_now}"
    )

    try:
        await bot.send_message(chat_id=ADMIN_CHAT_ID, text=text, parse_mode="HTML")
    except Exception as e:
        logging.error(f"Ошибка отправки лога в Telegram: {e}")


# --- ОБРАБОТЧИКИ АВТОРИЗАЦИИ ---

@dp.message(Command("start"), F.chat.type == "private")
async def cmd_start(message: types.Message):
    await message.answer("Для работы введите /login")

@dp.message(Command("login"), F.chat.type == "private")
async def start_auth(message: types.Message, state: FSMContext):
    await message.answer("Введите логин ГЛОНАСС:")
    await state.set_state(AuthStates.wait_login)

@dp.message(AuthStates.wait_login)
async def process_login(message: types.Message, state: FSMContext):
    await state.update_data(login=message.text)
    await message.answer("Введите пароль:")
    await state.set_state(AuthStates.wait_password)

@dp.message(AuthStates.wait_password)
async def process_password(message: types.Message, state: FSMContext):
    data = await state.get_data()
    async with httpx.AsyncClient() as client:
        r = await client.post(f"{GL_URL}/auth/login", json={"login": data['login'], "password": message.text})
        
        if r.status_code == 200:
            res_json = r.json()
            token = res_json.get("AuthId")
            user_guid = res_json.get("UserId")

            # ЖЕСТКАЯ ПРОВЕРКА: Токен действительно существует и не пустой?
            if token:
                await state.update_data(token=token, logged_user_guid=user_guid)
                await state.set_state(AuthStates.authenticated)
                await message.answer("✅ Вход выполнен! Используйте\n\n/add для добавления\n\n/delete для удаления")
            else:
                # Если 200 OK, но токена нет, значит сервер вернул ошибку текстом
                error_message = res_json.get("Message", "Неверный логин или пароль")
                await message.answer(f"❌ Ошибка авторизации: {error_message}\nПопробуйте снова /login")
                await state.clear()
        else:
            await message.answer(f"❌ Ошибка сервера ({r.status_code}). Попробуйте снова /login")
            await state.clear()

# ОБРАБОТЧИКИ ДОБАВЛЕНИЯ (/add)

@dp.message(AuthStates.authenticated, Command("add"), F.chat.type == "private")
async def start_add_process(message: types.Message, state: FSMContext):
    await message.answer("Введите авто, которое нужно ДОБАВИТЬ в уведомление:")
    await state.set_state(AuthStates.wait_vehicle_add)

@dp.message(AuthStates.wait_vehicle_add)
async def process_add_search(message: types.Message, state: FSMContext):
    headers = await get_headers(state)
    search_msg = await message.answer("🔍 Проверяю доступные уведомления...")
    
    v_id, v_name = await find_vehicle(headers, message.text)
    if not v_id:
        await search_msg.edit_text("❌ Не найдено. Если вы уверенны что объект существует,\nпопробуйте войти заново:\n/login")
        await state.set_state(AuthStates.authenticated) # Возвращаем в меню
        return

    await state.update_data(current_v_name=v_name)
    notifs = await find_notifs_for_add(headers, v_id)
    
    if notifs == "timeout":
        await search_msg.edit_text("⏳ Сервер ГЛОНАСС отвечает слишком медленно. Попробуйте еще раз через минуту.")
        await state.set_state(AuthStates.authenticated)
        return
    
    if not notifs:
        await search_msg.edit_text(f"🚘 <b>{v_name}</b> уже добавлен во все возможные уведомления.", parse_mode="HTML")
        await state.set_state(AuthStates.authenticated) # Возвращаем в меню
        return

    builder = InlineKeyboardBuilder()
    for n in notifs:
        builder.row(types.InlineKeyboardButton(
            text=f"Добавить в '{n['name']}'",
            callback_data=f"preadd_{n['id']}_{v_id}")
        )
    
    await search_msg.delete()
    await message.answer(f"Выберите уведомление для <b>{v_name}</b>:", 
                         reply_markup=builder.as_markup(), parse_mode="HTML")
    await state.set_state(AuthStates.confirm_add)
    
@dp.callback_query(F.data.startswith("preadd_"))
async def pre_confirm_add(callback: types.CallbackQuery, state: FSMContext):
    _, notif_id, v_id = callback.data.split("_")
    headers = await get_headers(state)
    
    # имя машины из текста
    state_data = await state.get_data()
    v_name = state_data.get("current_v_name", "Авто")

    notif_name = "выбранного уведомления"
    notif_type = None
    command_template = None # Переменная для хранения названия команды

    # запрос, чтобы получить детали уведомления
    async with httpx.AsyncClient() as client:
        r = await client.get(f"{GL_URL}/notifications/{notif_id}", headers=headers)
        if r.status_code == 200:
            data = r.json()
            
            notif_name = data.get("name", notif_name)
            notif_type = data.get("type")
            command_template = data.get("deviceCommandTemplate")

    builder = InlineKeyboardBuilder()
    builder.row(
        types.InlineKeyboardButton(text="✅ Подтверждаю", callback_data=f"doadd_{notif_id}_{v_id}"),
        types.InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_action")
    )
    
    # Проверяем, что это геозона (type == 0) И что в ней есть команда
    if notif_type == 0 and command_template:
        text_to_show = (
            f"<b>⚠️ ВНИМАНИЕ: ОТПРАВКА КОМАНДЫ ПО ГЕОЗОНЕ</b>\n\n"
            f"В этом уведомлении присутствует сработка по геозоне и <b>автоматическая отправка команды</b>: <i>«{command_template}»</i>.\n\n"
            f"Убедитесь, что <b>{v_name}</b> сейчас находится <b>ВНУТРИ</b> геозоны:\n"
            f"📍 <b>{notif_name}</b>\n\n"
            f"Если машина вне зоны, команда сработает мгновенно!\n\n"
            f"Вы берете на себя все риски?"
        )
    else:
        # Для всех остальных уведомлений (или геозон без команд) - обычный вопрос
        text_to_show = (
            f"Вы уверены, что хотите добавить <b>{v_name}</b> в уведомление:\n"
            f"🔔 <b>{notif_name}</b>?"
        )
    
    await callback.message.edit_text(text_to_show, reply_markup=builder.as_markup(), parse_mode="HTML")

@dp.callback_query(F.data.startswith("doadd_"))
async def final_add_execution(callback: types.CallbackQuery, state: FSMContext):
    _, notif_id, v_id = callback.data.split("_")
    headers = await get_headers(state)
    
    async with httpx.AsyncClient() as client:
        r = await client.get(f"{GL_URL}/notifications/{notif_id}", headers=headers)
        if r.status_code != 200:
            await callback.answer(f"Ошибка получения: {r.status_code}")
            return
            
        notif_data = r.json()

        v_list = notif_data.get("vehicleIds", [])
        target_v_id = int(v_id)
        
        if target_v_id not in v_list:
            v_list.append(target_v_id)
            notif_data["vehicleIds"] = v_list
            
            notif_data.pop("parentName", None)
            
            notif_data["active"] = True
            notif_data["validity"] = 90
            
            notif_data["activationTime"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # Отправка PUT запроса
            update_r = await client.put(f"{GL_URL}/notifications", json=notif_data, headers=headers)
            
            if update_r.status_code == 200:
                # КОД ЛОГИРОВАНИЯ
                state_data = await state.get_data()
                v_name = state_data.get("current_v_name", f"ID: {v_id}")
                user_guid = state_data.get("logged_user_guid")
                
                # Отправляем лог асинхронно, не задерживая ответ клиенту
                asyncio.create_task(
                    send_audit_log("➕ ДОБАВЛЕНИЕ", v_name, notif_data.get('name'), user_guid, headers, callback.from_user)
                )
                
                await callback.message.edit_text(
                        f"✅ <b>{v_name}</b> успешно добавлен в уведомление:\n"
                        f"📌 <b>{notif_data.get('name')}</b>\n"
                        f"⏳ Срок продлен на 90 дней.\n\n",
                        parse_mode="HTML"
                    )
            elif update_r.status_code == 403:
                await callback.message.answer("⚠️ Ошибка прав. Обратитесь в Тех. Поддержку 8-771-778-8868")
            else:
                await callback.message.answer(f"❌ Ошибка: {update_r.status_code}")
        else:
            state_data = await state.get_data()
            v_name = state_data.get("current_v_name", "Эта машина")
            await callback.answer(f"ℹ️ {v_name} уже есть в этом уведомлении.", parse_mode="HTML")
            
    await state.set_state(AuthStates.authenticated)

# ОБРАБОТЧИКИ УДАЛЕНИЯ (/delete)

# удаление начинается ТОЛЬКО по команде /delete
@dp.message(AuthStates.authenticated, Command("delete"), F.chat.type == "private")
async def start_delete_process(message: types.Message, state: FSMContext):
    await message.answer("Введите авто, которую нужно УДАЛИТЬ из уведомлений:")
    await state.set_state(AuthStates.wait_vehicle_del)

# cрабатывает только если мы ждем номер для удаления
@dp.message(AuthStates.wait_vehicle_del)
async def process_delete_search(message: types.Message, state: FSMContext):
    headers = await get_headers(state)
    search_msg = await message.answer("🔍 Ищу машину...")
    
    v_id, v_name = await find_vehicle(headers, message.text)
    if not v_id:
        await search_msg.edit_text("❌ Не найдено.\nЕсли вы уверенны что объект существует, попробуйте войти заново:\n/login")
        await state.set_state(AuthStates.authenticated)
        return

    await state.update_data(current_v_name=v_name)
    # Ищем уведомления, в которых есть эта машина
    notifications = await find_notification_with_car(headers, v_id)
    
    if notifications == "timeout":
        await search_msg.edit_text("⏳ Сервер ГЛОНАСС отвечает слишком медленно. Попробуйте еще раз через минуту.")
        await state.set_state(AuthStates.authenticated)
        return
    
    if not notifications:
        await search_msg.edit_text(f"🚘 <b>{v_name}</b> найден, но не числится в уведомлениях", parse_mode="HTML")
        await state.set_state(AuthStates.authenticated)
        return

    # Формируем ответ с кнопками
    response_text = f"📍 <b>{v_name}</b> найден в следующих уведомлениях:\n"
    builder = InlineKeyboardBuilder()
    
    for notif in notifications:
        response_text += f"• {notif['name']}\n"
        # Кнопка: ID уведомления и ID машины (через разделитель)
        builder.row(types.InlineKeyboardButton(
            text=f"Удалить из '{notif['name']}'",
            callback_data=f"del_{notif['id']}_{v_id}")
        )
    
    await search_msg.delete()
    await message.answer(response_text, reply_markup=builder.as_markup(), parse_mode="HTML")
    await state.set_state(AuthStates.authenticated)

@dp.callback_query(F.data.startswith("del_"))
async def process_delete(callback: types.CallbackQuery, state: FSMContext):
    _, notif_id, v_id = callback.data.split("_")
    data = await state.get_data()
    token = data.get("token")
    
    if not token:
        await callback.answer("Сессия не найдена. Авторизуйтесь через /login", show_alert=True)
        return

    headers = {"X-Auth": token, "Content-Type": "application/json"}
    
    async with httpx.AsyncClient() as client:
        r = await client.get(f"{GL_URL}/notifications/{notif_id}", headers=headers)
        if r.status_code != 200:
            await callback.answer(f"Ошибка получения: {r.status_code}")
            return
            
        notif_data = r.json()
        
        v_list = notif_data.get("vehicleIds", [])
        target_v_id = int(v_id)
        
        if target_v_id in v_list:
            # Удаляем ID из всех списков
            v_list = [i for i in v_list if i != target_v_id]
            notif_data["vehicleIds"] = v_list
            
            notif_data.pop("parentName", None)
            
            notif_data["active"] = True
            notif_data["validity"] = 90
            
            notif_data["activationTime"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            
            # Отправляем
            update_r = await client.put(f"{GL_URL}/notifications", json=notif_data, headers=headers)
            
            # 8. Анализ ответа для клиента
            if update_r.status_code == 200:
                res_json = update_r.json()
                # Проверка специфического кода ошибки ГЛОНАСС
                if isinstance(res_json, dict) and res_json.get("ApiCode") == 304:
                    await callback.message.answer("⚠️ Ошибка прав (ApiCode 304). Уведомление не изменено.")
                    await callback.answer()
                else:
                    # --- КОД ЛОГИРОВАНИЯ ---
                    state_data = await state.get_data()
                    v_name = state_data.get("current_v_name", f"ID: {v_id}")
                    user_guid = state_data.get("logged_user_guid")
                    
                    asyncio.create_task(
                        send_audit_log("➖ УДАЛЕНИЕ", v_name, notif_data.get('name'), user_guid, headers, callback.from_user)
                    )
                    # -----------------------------------
                    await callback.answer("✅ Успешно удалено и продлено!", show_alert=True)
                    await callback.message.edit_text(
                        f"✅ <b>{v_name}</b> удален из уведомления:\n"
                        f"📌 <b>{notif_data.get('name')}</b>\n"
                        f"⏳ Срок продлен на 90 дней.",
                        parse_mode="HTML"
                    )
            elif update_r.status_code == 403:
                await callback.message.answer("⚠️ Ошибка. У вашего аккаунта недостаточно прав.\nОбратитесь в нашу Тех. Поддержку 8-771-778-8868")
                await callback.answer()
            else:
                await callback.answer(f"❌ Ошибка сервера: {update_r.status_code}")
        else:
            state_data = await state.get_data()
            v_name = state_data.get("current_v_name", "Авто")
            await callback.answer(f"ℹ️ {v_name} уже удалена из этого уведомления.", parse_mode="HTML")

# --- ОБЩИЕ ОБРАБОТЧИКИ ---

# Обработчик для кнопки "Отмена"
@dp.callback_query(F.data == "cancel_action")
async def process_cancel(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(AuthStates.authenticated)
    await callback.message.edit_text("❌ Действие отменено.\nИспользуйте /add или /delete.")
    await callback.answer()

# Ловим любые текстовые сообщения, которые не подошли под команды
@dp.message(F.chat.type == "private")
async def echo_unhandled_messages(message: types.Message):
    await message.answer(
        "Пожалуйста, выберите действие командой\n\n"
        "/add - добавить авто в уведомление\n\n"
        "/delete - убрать авто из уведомления\n\n"
        "Если вы не авторизованы, введите /login."
    )

# Ловим любые нажатия кнопок (callback), которые не обработаны
@dp.callback_query()
async def echo_unhandled_callbacks(callback: types.CallbackQuery):
    await callback.answer(
        "Действие устарело или недоступно.\nПожалуйста, начните заново: /add или /delete", 
        show_alert=True
    )

async def main():
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
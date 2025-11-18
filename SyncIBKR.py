import json
import re
import csv
import os
from datetime import datetime
from typing import Optional, List, Dict
from collections import defaultdict

import requests
import yaml
from ibflex import client, parser, FlexQueryResponse, BuySell, FlexStatement, Trade
from ibflex.enums import AssetClass

# Create logger
import logging
logger = logging.getLogger(__name__)


def get_cash_amount_from_flex(account_statement: FlexStatement) -> dict:
    logger.info("Getting cash amount")
    base_currency = account_statement.AccountInformation.currency
    logger.info("Base currency: %s", base_currency)
    cash = {}
    for cash_report_currency in account_statement.CashReport:
        if cash_report_currency.currency == "BASE_SUMMARY":
            try:
                cash[base_currency] = float(cash_report_currency.endingCash)
                logger.info("Cash amount: %s", cash[base_currency])
                return cash
            except Exception as e:
                logger.info(e)
    return cash


def generate_chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def format_existing_act(act: dict, symbol_type: str = "symbol") -> dict:
    symbol = act.get("SymbolProfile", {symbol_type: ""}).get(symbol_type)

    if symbol is None or len(symbol) == 0:
        logger.warning("Could not find nested symbol type %s for activity %s: %s",
                       symbol_type, act["id"], act.get("SymbolProfile"))
        symbol = act.get("symbol", "")

    return {
        "accountId": act["accountId"],
        "date": act["date"][0:18],
        "fee": abs(float(act["fee"])),
        "quantity": abs(float(act["quantity"])),
        "symbol": symbol,
        "type": act["type"],
        "unitPrice": act["unitPrice"]
    }


def format_new_act(act: dict, symbol_type: str = "symbol") -> dict:
    return {
        "accountId": act["accountId"],
        "date": act["date"][0:18],
        "fee": abs(float(act["fee"])),
        "quantity": abs(float(act["quantity"])),
        "symbol": act.get(symbol_type, ""),
        "type": act["type"],
        "unitPrice": act["unitPrice"]
    }


def is_act_present(new_act, existing_acts, synced_acts_ids: set):
    # Precise comparison using the IBKR trade id
    comment = new_act["comment"]
    if comment is not None:
        # Extract the tradeID from the comment using regular expressions
        match = re.search(r"tradeID=(\d+)", comment)
        if match:
            trade_id = match.group(1)
            if trade_id in synced_acts_ids:
                return True

    # Legacy comparison
    for existing_act in existing_acts:
        formatted_act = format_existing_act(existing_act, "figi")
        formatted_new_act = format_new_act(new_act, "figi")
        if formatted_act == formatted_new_act:
            return True
        formatted_act = format_existing_act(existing_act, "isin")
        formatted_new_act = format_new_act(new_act)
        if formatted_act == formatted_new_act:
            return True
        formatted_act = format_existing_act(existing_act)
        formatted_new_act = format_new_act(new_act, "ibkrSymbol")
        if formatted_act == formatted_new_act:
            return True
    return False


def get_diff(old_acts, new_acts):
    diff = []
    synced_acts_ids = set()
    for old_act in old_acts:
        comment = old_act["comment"]
        if comment is not None:
            # Extract the tradeID from the comment using regular expressions
            match = re.search(r"tradeID=(\d+)", comment)
            if match:
                trade_id = match.group(1)
                synced_acts_ids.add(trade_id)

    for new_act in new_acts:
        if not is_act_present(new_act, old_acts, synced_acts_ids):
            if "figi" in new_act:
                del new_act["figi"]
            if "ibkrSymbol" in new_act:
                del new_act["ibkrSymbol"]
            diff.append(new_act)
    return diff


class SyncIBKR:
    #IBKRCATEGORY = "66b22c82-a96c-4e4f-aaf2-64b4ca41dda2"

    def __init__(self, ghost_host, ibkrtoken, ibkrquery, ghost_key, ghost_token, ibkr_account_id, ghost_account_name, ghost_currency, ghost_ibkr_platform, mapping_file='mapping.yaml'):
        self.account_id: Optional[str] = None
        if ghost_token == "" and ghost_key != "":
            self.ghost_token = self.create_ghost_token(ghost_host, ghost_key)
        else:
            self.ghost_token = ghost_token

        if self.ghost_token is None or self.ghost_token == "":
            logger.info("No bearer token provided, closing now")
            raise Exception("No bearer token provided")

        self.ghost_host = ghost_host
        self.ibkr_account_id = ibkr_account_id
        self.ghost_account_name = ghost_account_name
        self.ghost_currency = ghost_currency
        self.ibkrtoken = ibkrtoken
        self.ibkrquery = ibkrquery
        self.ibkrplatform = ghost_ibkr_platform

        # Load the configuration file
        with open(mapping_file, 'r') as file:
            config = yaml.safe_load(file)

        # Extract the symbol mapping from the configuration
        self.symbol_mapping = config.get('symbol_mapping', {})

    def parse_open_positions_csv(self, csv_file: str) -> List[Dict]:
        """
        Parse OpenPositions from IBKR CSV export.
        Returns list of positions with symbol, quantity, markPrice, currency, etc.
        """
        positions = []

        try:
            with open(csv_file, 'r') as f:
                reader = csv.reader(f)
                rows = list(reader)

                # Find the Open Positions section (starts with specific headers)
                for i, row in enumerate(rows):
                    if len(row) > 0 and row[0] == 'CurrencyPrimary' and i > 0:
                        # Check if this is the OpenPositions header
                        if 'AssetClass' in row and 'Symbol' in row and 'Quantity' in row:
                            header = row
                            # Parse positions rows
                            for j in range(i+1, len(rows)):
                                pos_row = rows[j]
                                # Stop when we hit the Trades section or empty row
                                if len(pos_row) < len(header) or pos_row[0] == 'ClientAccountID':
                                    break

                                try:
                                    # Map row to dict
                                    pos_dict = {}
                                    for k, col in enumerate(header):
                                        if k < len(pos_row):
                                            pos_dict[col] = pos_row[k]

                                    # Skip if essential fields missing
                                    if not pos_dict.get('Symbol') or not pos_dict.get('Quantity'):
                                        continue

                                    asset_class = pos_dict.get('AssetClass', '')
                                    # Skip options and CFDs for now (Ghostfolio doesn't support them well)
                                    if asset_class in ['OPT', 'CFD']:
                                        logger.info(f"Skipping {asset_class} position: {pos_dict.get('Symbol')}")
                                        continue

                                    positions.append({
                                        'symbol': pos_dict.get('Symbol'),
                                        'quantity': float(pos_dict.get('Quantity', 0)),
                                        'markPrice': float(pos_dict.get('MarkPrice', 0)),
                                        'positionValue': float(pos_dict.get('PositionValue', 0)),
                                        'currency': pos_dict.get('CurrencyPrimary', 'USD'),
                                        'assetClass': asset_class,
                                        'cusip': pos_dict.get('CUSIP', ''),
                                        'isin': pos_dict.get('ISIN', ''),
                                        'description': pos_dict.get('Description', '')
                                    })

                                except (ValueError, KeyError) as e:
                                    logger.warning(f"Error parsing position row: {e}")
                                    continue

                            break

            logger.info(f"Parsed {len(positions)} open positions from CSV")
            return positions

        except Exception as e:
            logger.error(f"Failed to parse open positions CSV: {e}")
            return []

    def reconcile_positions_with_trades(self, account_statement: FlexStatement,
                                        open_positions_csv: str = None) -> List[Dict]:
        """
        Build position reconciliation based on OpenPositions data.
        Returns activities needed to match current open positions.
        """
        activities = []

        # If CSV provided, use it for OpenPositions
        if open_positions_csv and os.path.exists(open_positions_csv):
            actual_positions = self.parse_open_positions_csv(open_positions_csv)
        elif account_statement.OpenPositions:
            # Use OpenPositions from FlexStatement
            actual_positions = []
            for pos in account_statement.OpenPositions:
                # Skip options - Ghostfolio doesn't support them
                if pos.assetCategory in [AssetClass.OPTION, AssetClass.FUTUREOPTION,
                                        AssetClass.OPTIONSONFUTURES, AssetClass.OPTIONSFUTURESSTYLE]:
                    logger.info(f"Skipping options position: {pos.symbol}")
                    continue

                actual_positions.append({
                    'symbol': pos.symbol,
                    'quantity': float(pos.position),
                    'markPrice': float(pos.markPrice),
                    'positionValue': float(pos.positionValue),
                    'currency': pos.currency,
                    'assetClass': pos.assetCategory.value if hasattr(pos.assetCategory, 'value') else str(pos.assetCategory),
                    'cusip': pos.cusip or '',
                    'isin': pos.isin or '',
                    'description': pos.description or ''
                })
        else:
            logger.warning("No OpenPositions data available")
            return []

        logger.info(f"Reconciling against {len(actual_positions)} actual open positions")

        # Create BUY transactions for each open position
        # Use recent date so it appears current
        reconciliation_date = datetime.now().isoformat()

        for pos in actual_positions:
            # Get proper symbol for Ghostfolio
            symbol = pos['symbol']
            isin = pos.get('isin', '')
            cusip = pos.get('cusip', '')

            # Prefer ISIN for better symbol resolution
            if isin:
                final_symbol = isin
            elif cusip and cusip in self.symbol_mapping:
                final_symbol = self.symbol_mapping[cusip]
            elif symbol in self.symbol_mapping:
                final_symbol = self.symbol_mapping[symbol]
            else:
                # Clean up symbol
                final_symbol = symbol.replace(' ', '-')

            # Map symbol for non-US exchanges
            if isin and isin in self.symbol_mapping:
                final_symbol = self.symbol_mapping[isin]
                logger.info(f"Transformed symbol {isin} into {final_symbol}")
            elif cusip and cusip in self.symbol_mapping:
                final_symbol = self.symbol_mapping[cusip]
                logger.info(f"Transformed symbol {cusip} into {final_symbol}")

            # Create BUY activity for the position
            activity = {
                'accountId': self.account_id,
                'comment': f'OpenPosition reconciliation | {pos.get("description", "")}',
                'currency': pos['currency'],
                'dataSource': 'YAHOO',
                'date': reconciliation_date,
                'fee': 0,  # No fee for reconciliation
                'quantity': abs(pos['quantity']),
                'symbol': final_symbol,
                'type': 'BUY',
                'unitPrice': pos['markPrice'],
            }

            activities.append(activity)
            logger.info(f"Reconciliation: BUY {pos['quantity']} {final_symbol} @ {pos['markPrice']} {pos['currency']}")

        return activities

    def sync_ibkr(self, use_open_positions: bool = False, open_positions_csv: str = None):
        logger.info("Fetching Query")
        response = client.download(self.ibkrtoken, self.ibkrquery)
        #logger.info("Parsing Query:\n%s", response)
        query: FlexQueryResponse = parser.parse(response)
        account_statement = self.get_account_flex_statement(query)
        activities = []
        date_format = "%Y-%m-%d %H:%M:%S"
        data_source = "YAHOO"

        try:
            self.ghost_currency = account_statement.AccountInformation.currency
        except Exception as e:
            logger.error("Error getting currency from IBKR account statement: %s", e)

        account_id = self.create_or_get_IBKR_accountId()
        if account_id == "":
            logger.info("Failed to retrieve account ID closing now")
            return
        self.set_cash_to_account(account_id, get_cash_amount_from_flex(account_statement))

        # Choose sync strategy
        if use_open_positions:
            logger.info("Using OpenPositions reconciliation mode")
            activities = self.reconcile_positions_with_trades(account_statement, open_positions_csv)
        else:
            logger.info("Using traditional trade history mode")
            for trade in account_statement.Trades:
                # Skip options contracts - Ghostfolio doesn't support them
                if trade.assetCategory in [AssetClass.OPTION, AssetClass.FUTUREOPTION,
                                           AssetClass.OPTIONSONFUTURES, AssetClass.OPTIONSFUTURESSTYLE]:
                    logger.info("Skipping options contract: %s (assetCategory: %s)", trade.symbol, trade.assetCategory)
                    continue

                if trade.openCloseIndicator is None:
                    logger.info("trade is not open or close (ignoring): %s", trade)
                elif trade.openCloseIndicator.CLOSE:
                    date = datetime.strptime(str(trade.dateTime), date_format)
                    iso_format = date.isoformat()
                    symbol = self.get_symbol_for_trade(trade, data_source)

                    if trade.buySell == BuySell.BUY:
                        buysell = "BUY"
                    elif trade.buySell == BuySell.SELL:
                        buysell = "SELL"
                    else:
                        logger.info("trade is not buy or sell (ignoring): %s", trade)
                        continue

                    activities.append({
                        "accountId": account_id,
                        "comment": f"tradeID={trade.tradeID}",
                        "currency": trade.currency,
                        "dataSource": data_source,
                        "date": iso_format,
                        "fee": abs(float(trade.ibCommission)),
                        "quantity": abs(float(trade.quantity)),
                        "symbol": symbol.replace(" ", "-"),
                        "type": buysell,
                        "unitPrice": float(trade.tradePrice),
                        "figi": trade.figi,
                        "ibkrSymbol": self.symbol_mapping[trade.symbol] if trade.symbol in self.symbol_mapping else trade.symbol
                    })

        diff = get_diff(self.get_all_acts_for_account(), activities)
        if len(diff) == 0:
            logger.info("Nothing new to sync")
        else:
            self.import_act(diff)

    def get_symbol_for_trade(self, trade: Trade, data_source: str):
        symbol = trade.symbol
        if data_source == "YAHOO":
            if trade.isin is not None and len(trade.isin) > 0:
                symbol = trade.isin # ISIN provides better mapping

        if symbol in self.symbol_mapping:
            logger.info("Transformed symbol %s into %s", symbol, self.symbol_mapping[symbol])
            symbol = self.symbol_mapping[symbol]
        else:
            logger.info("Symbol %s not found in mapping.", symbol)
        return symbol

    def create_ghost_token(self, ghost_host, ghost_key):
        logger.info("No bearer token provided, fetching one")
        token = {
            'accessToken': ghost_key
        }

        url = f"{ghost_host}/api/v1/auth/anonymous"

        payload = json.dumps(token)
        headers = {
            'Content-Type': 'application/json'
        }
        try:
            response = requests.request("POST", url, headers=headers, data=payload)
        except Exception as e:
            logger.info(e)
            return ""
        if response.status_code == 201:
            logger.info("Bearer token fetched")
            return response.json()["authToken"]
        logger.info("Failed fetching bearer token")
        return ""

    def set_cash_to_account(self, account_id, cash: dict):
        if cash is None or len(cash) == 0:
            logger.info("No cash set, no cash retrieved")
            return False
        for currency, amount in cash.items():
            amount = {
                "balance": amount,
                "id": account_id,
                "currency": currency,
                "isExcluded": False,
                "name": self.ghost_account_name,
                "platformId": self.ibkrplatform
            }
            logger.info("Updating Cash for account " + account_id + ": " + json.dumps(amount))

            url = f"{self.ghost_host}/api/v1/account/{account_id}"

            payload = json.dumps(amount)
            headers = {
                'Authorization': f"Bearer {self.ghost_token}",
                'Content-Type': 'application/json'
            }
            try:
                response = requests.request("PUT", url, headers=headers, data=payload)
            except Exception as e:
                logger.info(e)
                return
            if response.status_code == 200:
                logger.info(f"Updated Cash for account {response.json()['id']}")
            else:
                logger.info("Failed create: " + response.text)

    def delete_act(self, act_id):
        url = f"{self.ghost_host}/api/v1/order/{act_id}"

        payload = {}
        headers = {
            'Authorization': f"Bearer {self.ghost_token}",
        }
        try:
            response = requests.request("DELETE", url, headers=headers, data=payload)
        except Exception as e:
            logger.info(e)
            return False

        return response.status_code == 200

    def import_act(self, bulk):
        chunks = generate_chunks(sorted(bulk, key=lambda x: x["date"]), 10)
        for acts in chunks:
            logger.info("Adding activities:\n%s", json.dumps(acts, indent=4))

            url = f"{self.ghost_host}/api/v1/import"
            payload = json.dumps({"activities": acts})
            headers = {
                'Authorization': f"Bearer {self.ghost_token}",
                'Content-Type': 'application/json'
            }

            try:
                response = requests.request("POST", url, headers=headers, data=payload)
            except Exception as e:
                logger.info(e)
                return False
            if response.status_code == 201:
                logger.info("Added activities. Response:\n%s", json.dumps(response.json(), indent=4))
            else:
                logger.info("Failed to create: " + response.text)
            if response.status_code != 201:
                return False
        return True

    def addAct(self, act):
        url = f"{self.ghost_host}/api/v1/order"

        payload = json.dumps(act)
        headers = {
            'Authorization': f"Bearer {self.ghost_token}",
            'Content-Type': 'application/json'
        }
        logger.info("Adding activity: " + json.dumps(act))
        try:
            response = requests.request("POST", url, headers=headers, data=payload)
        except Exception as e:
            logger.info(e)
            return False
        if response.status_code == 201:
            logger.info(f"created {response.json()['id']}")
        else:
            logger.info("Failed create: " + response.text)
        return response.status_code == 201

    def create_ibkr_account(self):
        logger.info("Creating IBKR account")
        account = {
            "balance": 0,
            "currency": self.ghost_currency,
            "isExcluded": False,
            "name": self.ghost_account_name,
            "platformId": self.ibkrplatform
        }

        url = f"{self.ghost_host}/api/v1/account"

        payload = json.dumps(account)
        headers = {
            'Authorization': f"Bearer {self.ghost_token}",
            'Content-Type': 'application/json'
        }
        try:
            response = requests.request("POST", url, headers=headers, data=payload)
        except Exception as e:
            logger.info(e)
            return ""
        if response.status_code == 201:
            logger.info("IBKR account: " + response.json()["id"])
            return response.json()["id"]
        logger.info("Failed creating ")
        return ""

    def get_all_accounts(self):
        logger.info("Finding all accounts")
        url = f"{self.ghost_host}/api/v1/account"

        payload = {}
        headers = {
            'Authorization': f"Bearer {self.ghost_token}",
        }
        try:
            response = requests.request("GET", url, headers=headers, data=payload)
        except Exception as e:
            logger.info(e)
            return []
        if response.status_code == 200:
            return response.json()['accounts']
        else:
            raise Exception(response)

    def create_or_get_IBKR_accountId(self):
        if self.account_id is not None:
            return self.account_id

        accounts = self.get_all_accounts()
        logger.info("Accounts: %s", json.dumps(accounts, indent=4))
        for account in accounts:
            if account["name"] == self.ghost_account_name:
                logger.info("IBKR account: %s", account["id"])
                self.account_id = account["id"]
                return account["id"]

        self.account_id = self.create_ibkr_account()
        return self.account_id

    def delete_all_acts(self):
        acts = self.get_all_acts_for_account()

        if not acts:
            logger.info("No activities to delete")
            return True

        logger.info(f"Found {len(acts)} activities to delete")
        url = f"{self.ghost_host}/api/v1/order"

        payload = {}
        headers = {
            'Authorization': f"Bearer {self.ghost_token}",
        }
        account_id = self.create_or_get_IBKR_accountId()
        logger.info(f"Deleting all activities for account: {account_id}")
        try:
            response = requests.request("DELETE",
                                        url,
                                        headers=headers,
                                        params={"accounts": account_id},
                                        data=payload)
        except Exception as e:
            logger.error(f"Error during delete: {e}")
            return False

        logger.info(f"Delete response status: {response.status_code}")
        logger.info(f"Delete response body: {response.text}")
        return response.status_code == 200

    def get_all_acts_for_account(self, account_id: str = None, range: str = None, symbol: str = None):
        if account_id is None:
            account_id = self.create_or_get_IBKR_accountId()

        url = f"{self.ghost_host}/api/v1/order"

        payload = {}
        headers = {
            'Authorization': f"Bearer {self.ghost_token}",
        }
        try:
            response = requests.request("GET",
                                        url,
                                        headers=headers,
                                        params={"accounts": account_id,
                                                "range": range,  # https://github.com/ghostfolio/ghostfolio/blob/main/libs/common/src/lib/types/date-range.type.ts
                                                "symbol": symbol},
                                        data=payload)
        except Exception as e:
            logger.info(e)
            return []

        if response.status_code == 200:
            return response.json()['activities']
        else:
            return []

    def get_account_flex_statement(self, query: FlexQueryResponse) -> FlexStatement:
        return next(
            (flex_statement for flex_statement in query.FlexStatements if flex_statement.accountId == self.ibkr_account_id),
            None)

# 탈퇴 파기 프로토콜 P의 상태 전이 모델

논문 "백업 복구 후 탈퇴 계정의 DB 데이터 재등장 방지를 위한 파기 프로토콜"의 3절(모델 검증)에 쓴 코드다.
표준 라이브러리만 쓰며 Python 3.14.4에서 실행했다.

| 파일 | 내용 |
|---|---|
| `model.py` | 시도 1건 모델. P와 변형 9개를 전수 탐색해 Table 1, 최단 반례(Table 2), E 원인을 출력한다 |
| `model_n.py` | 같은 규칙을 시도 N건으로 넓힌 모델. N=1이면 `model.py`와 모든 행이 같다 |

## 실행

```
python3 model.py              # Table 1, 최단 반례, E 원인 (약 1분)
python3 model.py --detail M4  # 한 대상의 최단 경로를 상태와 함께 출력
python3 model_n.py 1          # N=1 교차 확인 (model.py와 같은 표)
python3 model_n.py 2 P        # 시도 2건 P (약 11분, 메모리 약 1.8GB)
```

## 출력과 논문의 대응

| 출력 | 논문 |
|---|---|
| `P`, `M1`~`M9` | Table 1의 대상. P는 제안 프로토콜, M1~M9는 장치를 하나씩 뺀 변형(modified) |
| `states` | Table 1 상태 수 |
| `I1`, `I2`, `I3` | Table 1의 O(0개 상태)/X(1개 이상) |
| `E` | Table 1 E 상태 수 |
| `T1`, `T2` | `T1`은 논문 2.1절 (1)의 시도 행 커밋, `T2`는 논문의 삭제 트랜잭션 |
| `refused` | 3.2절 "오래된 백업으로 복구해 재파기가 중단된 상태" |
| `not idem` | 3.2절 재파기 중단 후 재실행 시 최종 상태 불일치 (P는 0) |
| `Shortest counterexamples` | Table 2 (조건부 갱신 행 = M4, 스냅샷 점검 행 = M9) |
| `E causes of P` | E 상태의 원인별 대표 경로 (논문 본문에는 싣지 않음) |
| `model_n.py 2 P`의 `states` | 시도 2건 모델 상태 수 (논문 본문에는 싣지 않음) |

## 기대 출력 (`python3 model.py` 표 부분)

```
target  states    edges    I1    I2    I3     E  refused not idem  removed mechanism
P        29182   113814     0     0     0   356     3606        0  -
M1       12400    46324   128     0     0     0     1594        0  intent record written after T2
M2       33066   119583   262     0     0   356     3820        0  records on the server disk (lost with the server)
M3       75698   312068   372     0     0   918     7054        0  no retention rule (a compromised server can delete records)
M4       57115   224587  1202     0     0   356     7018        0  no conditional update (status overwritten without the pending condition)
M5       42535   165044   396     0     0   248     5156        0  cancel record written before the DB cancel commits
M6       29182   113814     0    18     0   356     3606        0  re-purge matches the member number only
M7       29520   114405     0     0   256   356     3644        0  re-purge ignores the attempt status in the restored DB
M8       56173   213526   281     0     0   776        0        0  no backup age check
M9       36968   142586    57     0     0   528     4578        0  no backup snapshot check
```

## 모델 범위

- 회원 A 1명, 탈퇴 시도 1건(`model_n.py`는 N건), 백업과 복구 각 최대 2회, 복구 후 같은 번호로 가입하는 회원 B.
- 트랜잭션은 원자적 사건이고, T2만 "검사 통과(커밋 중)"와 "커밋 완료"로 나눠 커밋이 늦게 끝나는 경우를 표현한다.
- 기록 만료는 2.2절의 조건(점검을 통과한 young 백업이면 백업 시각−Δ 이후에 쓴 기록은 남아 있다)을 제약으로 둔다.
  이 조건 자체는 모델이 아니라 논문 2.2절의 논증과 시험 환경 재현(M8, M9)으로 뒷받침한다.
- 사진 키 재확인과 즉시 취소는 계정 판정이나 사건 순서에 영향이 없어 변형에서 제외했다(논문 3.1절).
- 결론은 이 유한 모델에 한정된다.
